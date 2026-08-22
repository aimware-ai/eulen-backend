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
   implementations -- Stripe (§19.1), Elicit (§10.8), Firecrawl (§32.42), Sentry
   (§32.17) -- the vendor name is the capability's name and is used as such.
2. **Production refuses to boot without the secrets that must never silently fall
   back** -- `DATABASE_URL`, `REDIS_URL`, the provider key, the Stripe secrets and the
   Track A shared secret. `config/production.py` narrows those six fields to required;
   local and test take documented fallbacks so a fresh checkout runs (§30.3).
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

from enum import StrEnum
from typing import Any, ClassVar

from pydantic import Field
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
    """

    API = "api"
    WORKER = "worker"
    SCHEDULER = "scheduler"
    INGEST = "ingest"


class LogLevel(StrEnum):
    """Levels accepted by `LOG_LEVEL` (§25.1)."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class WebSearchProvider(StrEnum):
    """The web-search implementations behind one internal interface (§32.11)."""

    TAVILY = "tavily"
    BRAVE = "brave"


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


class AppSettings(BaseSettings):
    """Declares every environment variable the backend reads.

    Subclassed once per profile (`local`, `test`, `production`). Field names map to
    environment variables by uppercasing: `database_url` is `DATABASE_URL`. There is no
    environment prefix, deliberately -- a prefix would make the deployment surface
    disagree with the names the architecture uses.
    """

    model_config = SettingsConfigDict(
        frozen=True,
        case_sensitive=False,
        extra="forbid",
        env_prefix="",
        use_attribute_docstrings=True,
    )
    """`use_attribute_docstrings` promotes each field's docstring below to its schema
    description, so the prose explaining why a variable exists is the same text a
    generated configuration reference would carry -- there is no second place for it to
    drift from."""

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

    # ------------------------------------------------------- database (§4.1) — P2 ---

    database_url: str | None = None
    """Postgres connection string, pgvector required. Required in production. The
    database is portable on this string alone -- no vendor client, no vendor
    extension, no PostgREST (§32.67)."""

    # ---------------------------------------------------------- redis (§4.4) — P2 ---

    redis_url: str | None = None
    """Redis connection string, TLS (`rediss://`) in production (§32.6). Required in
    production. Backs job queues, credit buckets, admission control, generation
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

    # -------------------------------------------------- abuse prevention (§6) — P3 ---

    turnstile_secret_key: str | None = None
    """Cloudflare Turnstile server-side verification key (§6.1, §32.16)."""

    # ---------------------------------------------- transactional email (§6.2) — P3 ---

    email_api_key: str | None = None
    """Resend API key (§32.15), behind the internal mail interface. Supabase Auth's
    built-in mailer is deliberately not used in production, because its rate limits are
    not sized for real signup volume."""

    email_from_address: str | None = None
    """Envelope sender for transactional mail."""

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

    embedding_model: str | None = None
    """Provider-served embedding model, dimension ceiling 2000 (§32.14)."""

    # --------------------------------------------------------- billing (§19) — P4 ---

    stripe_secret_key: str | None = None
    """Stripe API key. Required in production. Stripe is the sole processor and the
    sole source of truth for money (§19.1, §19.2)."""

    stripe_webhook_secret: str | None = None
    """Signing secret for `stripe.Webhook.construct_event`. Required in production: an
    unverified webhook is an unauthenticated write to entitlement state (§19.2)."""

    stripe_price_mach_month: str | None = None
    """Stripe price id — Mach, monthly (§19.2)."""

    stripe_price_mach_year: str | None = None
    """Stripe price id — Mach, annual. Annual ships at launch and is the default toggle
    position (§19.2)."""

    stripe_price_escape_month: str | None = None
    """Stripe price id — Escape, monthly (§19.2)."""

    stripe_price_escape_year: str | None = None
    """Stripe price id — Escape, annual (§19.2)."""

    stripe_price_overage_credits: str | None = None
    """Stripe price id for an overage credit purchase (§18.7)."""

    # ----------------------------------------------- external retrieval (§10) — P8 ---

    elicit_api_key: str | None = None
    """Elicit credential, used only against the raw-retrieval endpoints
    `/search/papers` and `/search/trials` (§10.8, §32.41). An unavailable Elicit is a
    skipped rung of §10.1.1's hierarchy, never a failure."""

    firecrawl_api_key: str | None = None
    """Firecrawl hosted-API credential. Hosted only -- the server is AGPL-3.0 and
    self-hosting is architecturally excluded (§28, §32.42)."""

    web_search_provider: WebSearchProvider | None = None
    """Which implementation the web-search interface resolves to (§32.11)."""

    web_search_api_key: str | None = None
    """Credential for whichever provider `web_search_provider` selects. One variable,
    not one per vendor, because the provider sits behind one interface (§32.11)."""

    openalex_api_key: str | None = None
    """OpenAlex credential. Metered since February 2026, so this is a real cost line
    rather than a free source (§10.7.2)."""

    springer_nature_api_key: str | None = None
    """Springer Nature free-tier credential (§10.7)."""

    pubmed_api_key: str | None = None
    """NCBI E-utilities key for the PubMed/PMC open-access subset (§10.7)."""

    crossref_contact_email: str | None = None
    """Contact address identifying Eulen to Crossref's polite pool (§10.7)."""

    fetch_user_agent: str | None = None
    """Stable, attributable `User-Agent` naming the product with a contact URL. Honest
    identification stands regardless of §21.4's `robots.txt` posture: an unattributable
    crawler is the one that gets blocked wholesale, which costs retrieval coverage."""

    # ----------------------------------------------------- ingestion (§10.3) — P9 ---

    grobid_url: str | None = None
    """Base URL of the Grobid service handling the academic-reference lane. A separate
    JVM service, not a Python dependency (§32.13)."""

    # ------------------------------------------------------ analytics (§23) — P12 ---

    analytics_api_url: str | None = None
    """Tinybird ingestion endpoint -- Eulen's own append-only product analytics, cost
    ledger and retrieval telemetry sink (§4.5, §23.1)."""

    analytics_token: str | None = None
    """Tinybird ingestion token."""

    track_a_webhook_url: str | None = None
    """Track A's receiver, `POST /webhooks/eulen/`. One-way and push-only: Eulen sends
    and consumes nothing back (§2.3, §23.2)."""

    track_a_shared_secret: str | None = None
    """HMAC-SHA256 key for `X-Aimware-Signature`, and the credential authenticating the
    §23.4 reconciliation endpoint. Required in production."""

    # ----------------------------------------------------- transport (§21.7) — P12 ---

    cors_allowed_origins: tuple[str, ...] = ()
    """Client origins permitted by CORS. Explicitly configured, never left permissive
    (§21.7). Supplied as a JSON array, e.g. `["https://eulen.ai"]`."""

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
