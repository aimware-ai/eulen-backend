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
   implementations -- Stripe (§19.1), Firecrawl (§32.42), Sentry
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

    abuse_device_account_block_threshold: int = Field(default=6, gt=0)
    """Distinct accounts sharing one device signal within the window before the second
    rung fires — a soft block, and an `abuse.flag_raised` event (§6.3).

    Twice the challenge threshold: an actor that has answered or evaded a challenge and
    kept going is no longer plausibly a shared machine."""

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

    inference_request_timeout_seconds: float = Field(default=600.0, gt=0.0)
    """How long one provider call may take before it is a timeout (§20.5).

    A timeout is a provider failure: the turn fails honestly with a retryable state and
    the credit reservation is released, never a student charged for a call that did not
    answer.

    **600 seconds, measured rather than estimated (2026-09-20).** This field read 120 and
    said that §33.1 item 3's load test "is what replaces this estimate with a
    measurement". `eval/thinking/` is that measurement, for the dimension the load test
    did not vary: 504 real academic turns at every reasoning effort the route accepts.

    **A streamed turn was never the exposure.** `httpx` reads this as the gap *between*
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

    600 covers p99 of that distribution and would have failed 1 of the 72 measured turns
    at the default. Re-derive it from `eval/thinking/statistics-primary.json` if the
    default effort ever moves: the number is a property of the level, not of the route."""

    inference_max_retries: int = Field(default=2, ge=0)
    """Provider-side retries on a transient failure, before the turn fails (§20.5).

    §18.9's Group B classifies the retry as **platform cost**: a student is not charged
    for Eulen retrying its own provider. A rejected or dropped attempt returns no
    `usage` block, so there is nothing to record against it — the cost is real on the
    provider's side and unmeasurable on this one, which is why the register lists it
    rather than the ledger."""

    inference_stream_deadline_seconds: float = Field(default=900.0, gt=0.0)
    """A total bound on one streamed generation (§20.5), which nothing else provides.

    `inference_request_timeout_seconds` reaches the SDK as a single float, which `httpx`
    spreads across connect, read, write and pool. For a stream, `read` is the gap between
    bytes — so a generation that keeps emitting **has no total bound at all**, and
    §20.5's honest-failure path can never fire however long it runs.

    Not hypothetical. During `eval/thinking/`'s sweep one `max` turn streamed for **26
    minutes** and an `xhigh` turn for 17, with bytes arriving throughout. From outside the
    process a very slow generation and a silently stalled stream are indistinguishable,
    and the consequence for a student is the same either way: an answer that never
    arrives and never fails.

    **900 seconds, chosen against what actually happened.** Over 504 measured turns it
    would have fired on 2, and on **none** of the 72 at the production default (worst
    657 s) — so it bounds the pathological tail without touching a turn the product
    would have completed. A turn that exceeds it fails as `ProviderTimeoutError`: §20.5's
    retryable state, the reservation released, the student charged nothing. That is the
    outcome `EULEN_COMPETITIVE_LANDSCAPE.md` says students forgive; a silent stall is the
    one they do not."""

    inference_max_concurrency: int = Field(default=200, ge=1)
    """§20.2's bounded concurrency semaphore, sized to confirmed provider capacity.

    200, which is DeepInfra's documented default of **200 concurrent requests per
    model**; Eulen serves one model with no selector (§1), so the per-model figure is
    the account figure here. **[DECIDED — founder, 2026-08-24, from DeepInfra's
    published rate limits; §20.4 records the capacity as founder-confirmed but no figure
    reached `doc/INFERENCE_PROVIDER_COMPARISON.md`]**

    Enforced in Redis rather than per process, because the bound belongs to the provider
    and `api` scales horizontally (§30.1): a per-process semaphore under N replicas is
    an N-times-larger bound that changes whenever the platform scales, which is not a
    bound. Load beyond it is **absorbed by queueing, never a hard failure** (§20.1)."""

    inference_admission_aging_seconds: float = Field(default=30.0, gt=0.0)
    """§32.59's wait-time aging, as the one number the mechanism needs.

    Admission orders waiting requests by a **virtual deadline** — arrival instant plus a
    per-class offset — so a Standard-class request's effective priority rises with wait
    time by construction rather than by a timer that could be forgotten. This value is
    Standard's offset and the ceiling it buys: an Idle request outranks any Escape
    request arriving more than 30 seconds after it, and any Mach request arriving more
    than 15 seconds after it (Mach takes half the offset, Escape none).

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

    Recorded here rather than assumed, because the concern §33.1 item 3 raises is real and
    unmeasured: **no throughput or latency benchmark exists at Eulen's actual 256K
    operating point, for any provider** (§20.4), and every sourced figure was measured at
    short prompt lengths. It is a variable so that Phase 12's load test moves it with a
    configuration change rather than a release, in whichever direction the measurement
    points.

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
    §10.13's harness tunes; it is also the count at which descent through §10.1.1's
    hierarchy stops, because a turn with eight relevant passages has been satisfied and
    walking a further rung would spend latency for material nothing will read."""

    retrieval_candidate_limit: int = Field(default=50, ge=1)
    """How many candidates the hybrid arms produce before the cross-encoder (§10.5).

    §10.5's pipeline names "top ~50 → top k" explicitly. The reranker is the stage that
    earns its cost by *removing* passages, so the number in front of it is what decides
    how much it has to work with — too few and the rerank cannot recover a passage the
    lexical and vector arms ranked badly, too many and CPU milliseconds become CPU
    seconds on every grounded turn."""

    retrieval_rung_ceiling: int = Field(default=3, ge=1)
    """How many of §10.1.1's rungs one turn may actually consult.

    §10.1.1's second implementation requirement, as a number: "Descent is bounded by
    budget, not just by exhaustion... capped by the turn's own budget (§18.5) and a
    per-turn rung ceiling." Walking all five rungs on every turn multiplies latency and
    external cost for diminishing returns, and the rungs beneath the third are the
    expensive ones. Skipped rungs are recorded with their reason rather than silently
    omitted (§10.11)."""

    retrieval_descent_timeout_seconds: float = Field(default=8.0, gt=0.0)
    """The wall-clock deadline the whole descent shares, in seconds.

    The other half of §10.1.1's bounded descent. A rung that has not answered by the
    deadline reports `error` — never `empty`, which would be a false statement about the
    student's coursework (§10.11) — and the remaining rungs are recorded as skipped for
    budget. Eight seconds sits under the provider call it precedes rather than doubling a
    turn's latency."""

    retrieval_relevance_floor: float = Field(default=0.05, ge=0.0, le=1.0)
    """The score beneath which a candidate is not a result at all (§10.11).

    Without a floor, `empty` becomes unreachable: a vector index answers every query with
    *something*, and a rung that always returns its worst matches would satisfy the
    descent at rung one and never fall through. The floor is what makes "consulted, and
    genuinely nothing matched" a state the pipeline can reach.

    **It governs the corpus rungs**, whose lexical and vector arms are normalised onto
    `[0, 1]`. The external rungs take no floor: the academic rung's spine is a
    reciprocal-rank sum of about `1/60`, whose units are not a threshold anybody could set,
    and both external rungs are bounded instead by the provider's own limit and the rung's
    `wanted` cut."""

    retrieval_reranker_model: str | None = None
    """The cross-encoder §10.5's rerank stage runs, through `rerankers`.

    **Unset, because it was measured and could not ship.** The stage had no default and no value
    configured in this deployment, so it did not run — and the ordering it was supposed to improve
    was, in its absence, `(-credibility_boost, str(chunk_id))`, which is credibility followed by a
    UUID. A student's results arrived in UUID order, which is the absence of a ranking rather than a
    degraded one. This model does beat that ordering, and measured on four CPU threads with no GPU
    it costs **2.3–2.5 seconds per candidate** (`eval/launch/free_stack_rerank.json`): about 25 s
    for a single page of ten, and **~93 s at the forty candidates this file configures**, against
    the academic rung's eight-second descent budget. `rerank.py` degrades to the pre-rerank order on
    timeout, so the cost would be paid in full and the benefit never collected.

    Ordering is therefore carried by fusion, which is free and rank-fair. Set this to a model
    identifier on hardware with a GPU, where the arithmetic is different; it stays configuration
    rather than a constant precisely so that can be done without a code change (§30.3).

    **When it is set, use `BAAI/bge-reranker-v2-m3`.** It is preferred over the library's English
    defaults (`mixedbread-ai/mxbai-rerank-base-v1`) because Arabic is half this product's traffic:
    an English-only cross-encoder scoring Arabic pairs would score noise, which is worse than the
    UUID order it replaced because it would look like a ranking. It is an XLM-RoBERTa model and is
    trained across both languages this rung serves.

    Absent means the stage does not run and the turn records that it did not, so an unconfigured
    reranker degrades ordering rather than removing grounding. Reranking is CPU rather than tokens
    and is platform-borne either way (§18.9 Group C)."""

    retrieval_rerank_candidates: int = Field(default=40, gt=0)
    """How many candidates the cross-encoder is asked to score, at most.

    Six providers at `retrieval_candidate_limit` each is up to three hundred candidates, inside the
    half of an eight-second descent budget left after the fan-out. The list it cuts from is the
    *fused* one, so what is discarded is what the fusion already ranked lowest, and without a bound
    the stage that costs the most per candidate is the stage given the least bounded input.

    **Forty is a bound the model cannot hold to, which is why the reranker is unset rather than this
    changed.** At the measured 2.3–2.5 s per candidate (`eval/launch/free_stack_rerank.json`) this
    is ~93 s. It stays at forty because it is the right bound *if* the stage is switched on where it
    can finish inside the budget, and it is inert while `retrieval_reranker_model` is unset. A
    deployment that enables the reranker on CPU should lower this rather than raise it: ten
    candidates is already ~25 s."""

    retrieval_reranker_type: str | None = None
    """Which `rerankers` backend loads `retrieval_reranker_model`, where the library
    cannot infer it from the identifier alone. Absent lets the library choose."""

    # ------------------------------------------- book-library visual ranking (§10.5) ---
    # §33.1 item 5: confirmed on an independent corpus
    # (`eval/pixel/confirmatory-v1/PREREGISTRATION.md`) after first appearing on the
    # discovery corpus (`eval/pixel/books-v1/report.json`). See
    # `eulen/knowledge/library.py`'s `VisualPageSource` for how this degrades to the
    # existing hybrid ranking when unconfigured or unavailable.

    visual_embedding_base_url: str | None = None
    """The visual embedder's own native route, distinct from `inference_base_url`
    (§9.1, §33.1 item 5).

    **A separate endpoint, not the same one with a different path appended.** The
    confirmed model answers on DeepInfra's native `/v1/inference/{model}` route, not the
    OpenAI-compatible route `inference_base_url` and `embedding_model` use — the two were
    tried against each other and the OpenAI-compatible route refused the request
    (`eval/launch/pixel_retrieval.json`'s `model_capability_verified`:
    `shapes_that_do_not_work`). Configuration rather than derived from
    `inference_base_url` by string substitution, because that would assume a URL shape
    this settings surface does not otherwise commit to (§30.3's provider-agnostic naming)."""

    visual_embedding_model: str | None = None
    """The vision-language document embedder for book-library page ranking, or absent.

    **Absent means the book library ranks exactly as it did before this feature existed**
    — the same "configuration is not availability" honesty §32.44 applies to the reranker
    and the text embedding model. `nvidia/llama-nemotron-embed-vl-1b-v2` is the only
    production-viable candidate on the served provider, confirmed by an exhaustive
    catalogue re-survey rather than assumed (`eval/launch/pixel_embedding_catalogue_survey.json`,
    2026-09-17) — every other embeddings-type model on DeepInfra is either text-only, a
    general-photo CLIP encoder, or a reranker rather than an embedder. §28's licensing
    register carries this model's terms."""

    visual_embedding_dimensions: int = Field(default=2048, gt=0, le=4000)
    """The configured model's native output width — `halfvec`-indexable to 4000
    dimensions rather than `vector`'s 2000 (§32.14 governs `EMBEDDING_DIMENSIONS`, not
    this column). 2048 for the confirmed model, verified against real API responses from
    two independent runs rather than the vendor's claim alone
    (`eulen/knowledge/models.py`'s `VISUAL_EMBEDDING_DIMENSIONS`). Configuration rather
    than a bare constant because a future model change moves this and the migration's own
    `halfvec(N)` together, deliberately — changing it without a new migration would be
    exactly the drift `tests/eulen/data/test_migrations.py` exists to catch."""

    visual_embedding_price_per_million_usd: float = Field(default=0.01, ge=0.0)
    """USD per million input tokens, DeepInfra's published rate for the configured model
    (read 2026-09-10, `eval/launch/pixel_retrieval.json`'s
    `deepinfra_visual_embedding_availability`) — deliberately not
    `inference_input_price_per_million`, which carries the chat model's
    rate and is six times this one (`tools/pixel_retrieval.py`'s own note on the same
    distinction)."""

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
    `inference_request_timeout_seconds` (120s) because this is a single-image embedding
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
    """How long one routing classification is reused, per (thread, normalised turn).

    §10.2: "Results are cached briefly per (thread, normalised turn) so a resend or a
    regenerate does not re-pay for classification." Brief rather than long, because the
    thread the key names keeps moving: five minutes covers a student pressing regenerate
    or editing a message, and expires long before the same words could mean something
    different later in the same conversation."""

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

    # ------------------------------------- entitlements & metering (§18) — P4 ---
    #
    # §18.1: "These values are configuration, read from a single source, never
    # scattered as literals." This block is that source, and §18.3 puts `w_aux` in it
    # explicitly -- "a coefficient, held in the same configuration source as the bucket
    # capacities, not a constant in code".
    #
    # Every value here is re-derivable by running `economics/run.py`, and the
    # recalibration trigger §18.1 sets is the first 30 days of production traffic or the
    # first 1,000 active users, whichever comes first. That is why they are environment
    # variables with documented defaults rather than constants: a recalibration is a
    # configuration change, not a release.

    credit_safety_margin: float = Field(default=1.1907, gt=0.0)
    """The margin on the measured cost of a credit -- **computed, not chosen** (§18.1).

    The previous figure was "a 35% padding", a round number with no derivation. This one is
    the product of two measured factors (`eval/economics/calibration.json`):

    * **1.1148 -- estimation and realisation, composed.** Resample the measured turns (the
      peg is a mean over a few hundred of them, and the true mean is not exactly theirs),
      then draw one window's worth of turns from each resample (a known mean still does not
      say what one window will cost), and take the 95th percentile of the window mean over
      the point estimate. 20,000 draws, seeded. Evaluated at the **tightest** window any
      tier has -- 79 turns, Idle's 5-hour -- because the factor falls as a window grows, so
      the smallest covers every other with room to spare.
    * **1.0681 -- the language mix.** The corpus is half Arabic by construction, so the peg
      describes a 50/50 population; real traffic will not be 50/50 and nobody knows which
      way it leans. The charge is language-blind by founder decision of 2026-09-22, so the
      peg has to stand up to a population that is entirely the dearer language. Pooled
      across all three dials rather than taken at the default one, because the per-dial
      ratios are 1.32/1.05/1.23 and a margin set by whichever cell was quietest would not
      be a measurement.

    Re-derive with `tools.economics_calibration derive`, which reads this file's values and
    reports them beside the measured ones."""

    credit_cost_usd: float = Field(default=0.00088, gt=0.0)
    """Safety-margin-inclusive cost of one credit, in USD (§18.1).

    **`credit_safety_margin` x the measured cost of one Low-reasoning message**, which is
    what `accounts/ledger.py`'s `baseline_cost()` computes from the token shape recorded
    there: 1.1907 x $0.000739 = $0.00088. This is the number the whole credit abstraction is
    pegged to, and the one overage pricing derives from (§18.7).

    **It was $0.000257, and that figure had already drifted.** It was `0.00019 x 1.35`, and
    the `0.00019` implies an input price of $0.08/M -- the August rate, corrected to the
    published $0.06/M on 2026-09-10. `baseline_cost()` followed that correction and this
    constant did not, so the two disagreed by 9.4% with nothing to notice. §18.1 wants these
    values environment-settable so a recalibration is a configuration change rather than a
    release, which rules out deriving one from the other here -- `config` does not import the
    application. `tests/eulen/accounts/test_ledger.py` asserts the relationship instead, so
    the next drift is a failing test."""

    overage_price_multiplier: float = Field(default=1.4, ge=1.0)
    """Markup on `credit_cost_usd` at which overage credits are sold (§18.7).

    1.4x -- a modest markup, not sold at cost, simulated to close most of the
    Deep-Research-on-Mach heavy-usage margin gap without being punitive. It is the
    divisor that turns a Stripe purchase amount into a credit grant, which is why it
    lives here rather than being re-derived at the call site."""

    # -- General pool: text, attachments, Council, Deep Research (§18.1, §18.2) --------

    credits_idle_5h: float = Field(default=166.0, ge=0.0)
    """Idle's 5-hour general-pool capacity, in credits (§18.1). [DECIDED]

    **Rescaled 2026-09-22, and the decided fact is unchanged.** Re-pegging the credit to
    measured cost changes what a credit *is*, so every capacity denominated in one had to
    move or silently mean something else. **[DECIDED -- founder, 2026-09-22]** the anchor is
    *delivered turns*: 292 credits bought 78.9 default-dial turns per window and 166 buys
    78.9, so a student sees no change at all. What changed is that the window is now
    budgeted at $0.146 against a measured cost of $0.123, where before it was budgeted at
    $0.075 against the same $0.123 -- a 1.19x headroom in place of a 0.61x shortfall.

    Every other capacity below is rescaled by the same ratio and for the same reason."""

    credits_idle_5d: float = Field(default=541.0, ge=0.0)
    """Idle's 5-day general-pool capacity (§18.1). [DECIDED]"""

    credits_mach_5h: float = Field(default=416.0, ge=0.0)
    """Mach's 5-hour general-pool capacity (§18.1). [DECIDED]"""

    credits_mach_5d: float = Field(default=1353.0, ge=0.0)
    """Mach's 5-day general-pool capacity (§18.1). [DECIDED]"""

    credits_escape_5h: float = Field(default=999.0, ge=0.0)
    """Escape's 5-hour general-pool capacity (§18.1). [DECIDED]"""

    credits_escape_5d: float = Field(default=3248.0, ge=0.0)
    """Escape's 5-day general-pool capacity (§18.1). [DECIDED]

    The 5-day:5-hour ratio is 3.25x across every tier, deliberately widened from a
    first-pass 2.222x so a realistic multi-day exam-period pattern fits without granting
    five independent maximal days (`EULEN_UNIT_ECONOMICS.md` §10.3)."""

    # -- Web-search quota: the separate pool (§18.2) -----------------------------------
    #
    # §33.2 item 8 recorded these as genuinely undecided -- "a separate quota needs
    # per-tier numbers that no document supplies" -- and the implementation plan's §15
    # named it the one item on the critical path. They are derived rather than invented:
    # `economics/` now models the third and fourth buckets, and these are its output at a
    # web-search budget share of the tier's monthly COGS ceiling, approved by the
    # founder on 2026-08-23.
    #
    # One budget share across all three tiers, so the entitlement matrix's "Included,
    # capped / Higher cap / Highest cap" ladder (`EULEN_UX_BLUEPRINT.md` §10.2) falls out
    # of the ceilings rather than being three separate judgments. The ceilings were
    # re-derived from these capacities on 2026-09-24 (`economics/`), so the share is now
    # the value that reproduces them rather than 0.25 of the old assumed budgets.
    #
    # The 5-hour bucket is what binds in practice, not the monthly budget: one call
    # weighs 8.12 credits against a ~1-credit baseline message, so Idle's 18.8 credits is
    # 2.3 calls -- enough for two consecutive searches on one question. Full-allowance cost
    # is +$0.19/user/month on Idle, +$0.46 on Mach, +$1.11 on Escape, and the general-pool
    # capacities above are unchanged by it.

    web_search_credits_idle_5h: float = Field(default=18.8, ge=0.0)
    """Idle's 5-hour web-search capacity, in credits (§18.2). ~2.3 calls."""

    web_search_credits_idle_5d: float = Field(default=61.2, ge=0.0)
    """Idle's 5-day web-search capacity (§18.2). ~7.5 calls."""

    web_search_credits_mach_5h: float = Field(default=47.1, ge=0.0)
    """Mach's 5-hour web-search capacity (§18.2). ~5.8 calls."""

    web_search_credits_mach_5d: float = Field(default=152.7, ge=0.0)
    """Mach's 5-day web-search capacity (§18.2). ~18.8 calls."""

    web_search_credits_escape_5h: float = Field(default=112.9, ge=0.0)
    """Escape's 5-hour web-search capacity (§18.2). ~13.9 calls."""

    web_search_credits_escape_5d: float = Field(default=366.4, ge=0.0)
    """Escape's 5-day web-search capacity (§18.2). ~45.1 calls."""

    # -- Action weights (§18.3) --------------------------------------------------------
    #
    # `EULEN_UNIT_ECONOMICS.md` §2.2's table, as regenerated by `economics/run.py`. The
    # unrounded figures are used rather than the architecture's "~" shorthand, because
    # rounding 8.12 down to 8 would silently change what a tier's allowance buys.

    credit_weight_low: float = Field(default=1.0, gt=0.0)
    """A Low-reasoning message. The peg: 1 credit is this, by definition (§18.3)."""

    credit_weight_medium: float = Field(default=1.3, gt=0.0)
    """A Medium-reasoning message (§18.3). **Measured 2026-09-22**, was an assumed 2.5."""

    credit_weight_high: float = Field(default=1.9123, gt=0.0)
    """A High-reasoning message (§18.3). **Measured 2026-09-22**, was an assumed 6.

    The two multipliers were `EULEN_UNIT_ECONOMICS.md` §2.1's words: *"Medium ~ 2.5x Low's
    token volume, High ~ 6x"*, ASSUMED because no traffic existed. 216 turns at each dial
    put them at **1.30** and **1.91**. The assumption was wrong in shape, not just in scale:
    it treated the whole turn as scaling with the dial, when the input is roughly fixed and
    only the output grows -- and the output grows sub-linearly because reasoning tokens
    replace, rather than add to, part of the answer.

    **What this changes for a student.** A High turn cost 7.2 credits with `w_aux` and now
    costs 2.72, so the same window buys 2.6x as many of them. That is not a concession: it
    is what a High turn always cost, charged correctly. Corroborated independently by
    wall-clock occupancy, which is the other constrained resource a turn consumes -- mean
    latency across the same turns gives ratios of 1.00/1.47/1.92 against these 1.00/1.30/1.91
    (`eval/thinking/`). Two unrelated measures of the same ladder agreeing is what makes
    this a measurement rather than one number's opinion."""

    credit_weight_council: float = Field(default=9.5615, gt=0.0)
    """One Council deliberation -- four panelists plus a synthesis pass (§18.3).

    **5 x `credit_weight_high`**, which is the model §13.5 fixes and `council_panelist_count`
    reconciles against. It moved because the High weight moved, not because Council's shape
    was re-measured; the "5 High-reasoning-equivalent" basis is unchanged and still
    un-measured."""

    credit_weight_attachment: float = Field(default=21.6533, gt=0.0)
    """Processing one attachment, at an assumed five pages (§18.3).

    **$0.016 / the peg.** Re-pegged on 2026-09-22 and not re-measured: the dollar figure is
    `ACADEMIC_SOURCE_RESEARCH.md` §4.1's observed per-page price against an ASSUMED page
    count, exactly as before. Re-pegging the credit without rescaling this would have
    quietly made an attachment 4.25x dearer in real terms, which is the opposite of leaving
    it alone."""

    credit_weight_deep_research: float = Field(default=663.132, gt=0.0)
    """One Deep Research run (§18.3).

    The single largest weight in the model, and the least certain: it amortizes a
    $49/month seat nobody is buying over an assumed 100 calls a month. §33.2 item 1
    closed the Elicit dependency this number was built against on 2026-09-18, and §33.2
    item 2 records that the number is now stale bookkeeping pending re-derivation from
    what Deep Research actually costs without it -- not a live estimate. It stays
    configuration so that re-deriving it moves a variable rather than a release."""

    credit_weight_web_search: float = Field(default=8.12, gt=0.0)
    """One web-search call, drawn from the separate quota rather than the general pool
    (§18.2, §18.3).

    **$0.006 / the peg.** Re-pegged on 2026-09-22, not re-measured. The web-search pool's
    own capacities below are rescaled by the same ratio, so every tier buys the same number
    of calls per window it bought before."""

    credit_weight_auxiliary: float = Field(default=0.8075, ge=0.0)
    """`w_aux` -- the additive per-turn auxiliary weight (§18.3, §32.68).

    Covers the model calls a user turn causes but did not request: the router on every
    turn, the memory lifecycle judge, compaction when it fires, title generation on a
    thread's first turn, and skill suggestion. Settlement keeps it as a flat charge while
    settling the turn's own work against reality (`ledger.settle`), because most of that
    work runs after the turn settles.

    **Additive, never a multiplier.** The auxiliary work does not scale with reasoning
    tier -- the router runs at `off` effort whether the turn is Low or High -- so a
    multiplier would overcharge High-reasoning turns for work that costs the same on
    every turn.

    **0.8075, measured 2026-09-22** (`eval/economics/calibration.json`,
    `uv run python -m tools.economics_calibration`). 324 multi-turn threads across both
    languages and all three dials, with §25.2's cost stream collected in process: the
    auxiliary work costs **$0.000597 per turn**, which is 0.8075 of the measured peg.

    **The number moved for two reasons that pull opposite ways, and both are real.** The
    peg it is expressed against grew 4.25x, which alone would have taken 1.2 down to about
    0.28. Against that, the 2026-09-11 calibration could only see **half** the auxiliary
    work: it drew on `credit_ledger`, and a ledger row sums the calls that settle inside the
    turn's reservation -- the generation and the router. The memory-lifecycle judge runs
    asynchronously after the turn settles (§11.3) and reaches the per-call stream only.
    Measuring from that stream instead roughly doubles the figure.

    **The additive form is now measured rather than asserted.** §18.3 argues `w_aux` must
    not be a multiplier because the auxiliary work does not scale with the reasoning tier.
    Across the three dials the measured auxiliary cost is $0.000598 / $0.000607 / $0.000593
    -- a spread under 2.5%, against a generation call that varies 1.9-fold over the same
    turns. Across all seven wire efforts on the ledger-visible portion, Kruskal-Wallis gives
    p = 0.39.

    That 1.2 was chosen as "the lowest value at which the heaviest measured turn costs no
    more per charged credit than `credit_cost_usd`" no longer applies: the weights are now
    each dial's measured cost over the peg, so **every dial consumes its window at exactly
    the same rate** and no choice of coefficient is needed to make one of them fit.
    `tests/eulen/accounts/test_ledger.py` asserts that."""

    # -- Provider token pricing, for the cost ledger (§25.2) ---------------------------

    inference_input_price_per_million: float = Field(default=0.06, ge=0.0)
    """USD per million input tokens (§9.1).

    **DeepInfra's published standard-tier rate for the configured model**, read from its
    own API on 2026-09-10 (`/v1/openai/models`, `metadata.pricing.input_tokens`) and
    corroborated by the model's public pricing page. It replaces an earlier 0.08, which
    was 33% high: erring upward is the safe direction for a refusal, but §25.2 exists to
    turn assumptions into measurements, and a rate the provider publishes is not an
    assumption. See `eval/launch/deepinfra_cached_pricing.json`."""

    inference_output_price_per_million: float = Field(default=0.18, ge=0.0)
    """USD per million output tokens (§9.1). DeepInfra's published standard-tier rate for
    the configured model, confirmed unchanged on 2026-09-10."""

    inference_cached_input_price_per_million: float | None = 0.015
    """USD per million cached input tokens (§9.1, §33.1 item 4).

    **§33.1 item 4's remaining half, now settled.** The item asked whether DeepInfra
    *prices* cached input differently at all; it does, and the rate is a quarter of the
    input rate. Established 2026-09-10 from DeepInfra's own API
    (`metadata.pricing.cache_read_tokens = 0.015`, the model tagged `prompt_cache`) and
    corroborated by its catalogue, which expresses the same figure as a 0.25 multiplier,
    and by the model's public pricing page. Evidence:
    `eval/launch/deepinfra_cached_pricing.json`.

    **There is no cache-*write* charge for this model.** `rate_per_input_token_cache_write`
    and the explicit-cache fields are null for `-0731`, so populating the prefix cache is
    free -- which is what makes §32.32's trailing-role Council layout a saving rather than
    a trade. The sibling non-`-0731` model does charge for retention; it is a different
    model and its rates do not apply here.

    Left as `float | None` rather than made required: a deployment on another route has no
    reason to inherit this number, and `None` still means "bill cached input at the full
    input rate", which overstates a cost and never understates one."""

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

    # --------------------------------- vendor unit pricing (§18.9 Groups C, F) — P12 ---
    #
    # What a thousand of each vendor's own billing units cost, for the half of §25.2's
    # ledger that is not measured in tokens (`eulen.accounts.ledger.VendorRates`). Per
    # *thousand* because that is the denominator all of these vendors publish in.
    #
    # **`None` means "nobody has told this deployment the price", and it is a real answer
    # rather than a missing one.** A vendor with no rate here still has every call
    # recorded, with its unit count and a null cost, and every aggregate carries the
    # unpriced units beside its dollar total -- so the register reads "1,240 requests, not
    # priced" instead of "$0.00", which is what it used to say about spend it had simply
    # never recorded. A rate of `0.0` is the other fact entirely: genuinely free at this
    # tier, measured, and not to be confused with the first.
    #
    # Only the two figures this repository can source are defaulted. The rest are left
    # unset on purpose: §8.3 forbids guesswork, and a plausible-looking invented price
    # would be far worse than an honest absence, because it would sum.

    vendor_price_azure_document_intelligence_per_1k_pages: float | None = Field(
        default=10.0, ge=0.0
    )
    """USD per 1,000 pages read by Azure Document Intelligence (§18.9 Group C).

    **The S0 standard-tier `prebuilt-layout` rate**, which is the model §10.3.4's
    acceptance gate selected and the one `eval/ocr/README.md` records at "$10 per 1,000
    pages" -- against `prebuilt-read`'s $1.50, rejected there because English handwriting
    fidelity collapses from 0.808 to 0.551 and takes §7.6's bar with it.

    A deployment scoring on the **F0 free tier** -- 500 pages a month, billed nothing --
    sets this to `0.0`, and the resulting zero is a measured one rather than an unpriced
    one. That distinction is exactly the one the OCR report already draws when it says its
    published cost per page "is *not* the production figure"."""

    vendor_price_openalex_per_1k_requests: float | None = Field(default=1.0, ge=0.0)
    """USD per 1,000 billed OpenAlex searches (§10.7.2, §18.9 Group F, §33.1 item 9).

    OpenAlex introduced usage-based pricing in February 2026: an API key is mandatory for
    production, each key carries $1/day of free usage, and **search is billed at $1 per
    1,000 calls** (`eulen/knowledge/external/providers/openalex.py`'s own correction of
    record). Lookup of a single work by id is free and is not recorded.

    **The free daily allowance is not modelled here and the resulting figure is an upper
    bound.** Subtracting it would need the fleet's whole-day search count at the moment of
    each call, which no single process has; an overstatement is the safe direction for a
    cost figure, and §33.1 item 9 is settled on search *volume*, which this records
    exactly."""

    vendor_price_firecrawl_per_1k_requests: float | None = None
    """USD per 1,000 Firecrawl requests (§18.9 Group F).

    Unset: §18.9 records Firecrawl's plan minimum as a fixed floor and does not state a
    per-request marginal price, and this repository has no measurement of one. Requests are
    counted and reported as unpriced until an operator sets the figure from the plan they
    actually bought."""

    vendor_price_brave_per_1k_requests: float | None = None
    """USD per 1,000 Brave Search API requests (§18.9 Group F). Unset for the same reason
    as Firecrawl: §18.9 carries a plan minimum, not a per-call price."""

    vendor_price_tavily_per_1k_requests: float | None = None
    """USD per 1,000 Tavily requests (§18.9 Group F). Unset, as above -- and separately
    from Brave rather than behind `web_search_provider`'s one interface, because the two
    are billed by two vendors on two contracts even though §32.11 hides that from the
    request path."""

    vendor_price_exa_per_1k_requests: float | None = None
    """USD per 1,000 Exa requests (§18.9 Group D, §33.1 item 6).

    Unset: Exa is an evaluation-only vendor whose arm was run against a trial credential,
    and no per-request price was recorded at the time. The requests are counted, which is
    what makes the figure recoverable the day someone reads the invoice."""

    # ----------------------------------------------- external retrieval (§10) — P8 ---

    firecrawl_api_key: str | None = None
    """Firecrawl hosted-API credential. Hosted only -- the server is AGPL-3.0 and
    self-hosting is architecturally excluded (§28, §32.42)."""

    web_search_provider: WebSearchProvider | None = None
    """Which implementation the web-search interface resolves to (§32.11)."""

    web_search_api_key: str | None = None
    """Credential for whichever provider `web_search_provider` selects. One variable,
    not one per vendor, because the provider sits behind one interface (§32.11)."""

    eval_tavily_api_key: str | None = None
    """§33.1 item 7's bilingual provider comparison (`tools/websearch_provider.py`),
    deliberately named after the vendor rather than sitting behind
    `web_search_provider`/`web_search_api_key`'s one interface.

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

    disabled_retrieval_providers: tuple[str, ...] = ()
    """Outbound content vendors this deployment must not call (§32.44, §32.73).

    **The availability fact §32.44 requires and four of §10.7's providers cannot express.**
    `doaj`, `crossref`, `arxiv` and `pubmed` need no key, so their `available()` returned
    `True` unconditionally: no configuration could stop Eulen calling them, and a vendor
    incident, a lapsed agreement or a legal takedown had no lever short of a code deploy.
    §32.44's rule that configuration is never *availability* has a mirror image — availability
    has to be something configuration can decide.

    Names are §32.73's vendor keys: `arxiv`, `doaj`, `pubmed`, `openalex`, `springer`,
    `crossref`, `brave`, `tavily`, `firecrawl`. An unrecognised name is a boot
    failure rather than a no-op, because a deployment that believed it had stopped calling a
    vendor would otherwise still be calling it (§30.3). Supplied as a JSON array, e.g.
    `["arxiv"]`; the empty default disables nothing.

    What a disabled vendor reports depends on who owns it. Rung 4 and rung 5 have one vendor
    each, so disabling it makes the rung `source_unavailable`. A disabled academic provider is
    simply one fewer in rung 3's fan-out, which is the same fact §10.7 already expresses for
    an unset key — fewer providers answered."""

    openalex_api_key: str | None = None
    """OpenAlex credential. Metered since February 2026, so this is a real cost line
    rather than a free source (§10.7.2)."""

    springer_nature_api_key: str | None = None
    """Springer Nature free-tier credential (§10.7)."""

    pubmed_api_key: str | None = None
    """NCBI E-utilities key for the PubMed/PMC open-access subset (§10.7)."""

    crossref_contact_email: str | None = None
    """Contact address identifying Eulen to Crossref's polite pool (§10.7)."""

    fetch_user_agent: str = "EulenBot/1.0 (+https://eulen.ai/bot)"
    """Stable, attributable `User-Agent` naming the product with a contact URL. Honest
    identification stands regardless of §21.4's `robots.txt` posture: an unattributable
    crawler is the one that gets blocked wholesale, which costs retrieval coverage.

    **A real default rather than `None`, and it is the one field in this block that has
    one.** Every other Phase 8 variable is a credential or an endpoint, where absent
    honestly means "this rung is unavailable" (§32.44). Identification is not that kind of
    fact: a deployment with no `User-Agent` does not fetch less politely, it fetches
    *anonymously*, which is the exact posture §21.4 names as the thing that gets a crawler
    blocked wholesale. So the default identifies Eulen, and a deployment that wants a
    different contact address overrides it."""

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
    """How long a superseded chunk is kept before an *uncited* one may be swept.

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
    """The share of letters that must be Arabic script for a candidate to survive
    §10.7.1's local language re-verification.

    **Both upstream Arabic flags are demonstrably noisy and neither may be trusted**
    (§10.7.1): OpenAlex's `language` is `langdetect` run over an abstract -- both records
    sampled at random from `filter=language:ar` during verification were English-language
    false positives -- and DOAJ's article-level filter is the *journal's* declared language,
    where the first sampled article from an Arabic-designated journal was Indonesian. So
    Eulen re-verifies against each candidate's own title and abstract.

    A quarter rather than a half, because a genuine Arabic abstract routinely carries Latin
    script -- an English title beside the Arabic one, transliterated author names, a DOI, a
    chemical formula, a citation -- while an English false positive carries essentially no
    Arabic. §33.1 item 8 is the standing instruction to tune this against §10.13's gold set,
    which is why it is a variable rather than a literal.

    **Tuned 2026-09-10, and 0.25 stands** (`tools/language_threshold.py`,
    `eval/launch/language_threshold.json`). Over the gold set's 216 labelled documents the
    lowest genuine Arabic record scores 0.679 and the highest non-Arabic one scores **0.0**
    -- not low, absent -- so every threshold in [0.01, 0.67] makes no error, and 0.25 makes
    none: no false positive, no false negative. It sits 0.43 below the nearest genuine Arabic
    record and 0.25 above the nearest impostor. Moving it to the interval's midpoint would buy
    margin on the side with no pressure at all and spend it on the side that has some.

    **The wild is the reason the check exists, and it was measured too.** Of 150 records
    drawn live from DOAJ's Arabic-designated journals, **59 -- 39.3% -- are not Arabic**, and
    0.25 drops every one. §10.7.1 previously rested this on one anecdote ("the first sampled
    article was Indonesian"); it is now a rate. The check does not separate Arabic from
    Persian, which shares the script, and §10.7.1 does not ask it to."""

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

    Unset removes the image, handwriting and scanned-PDF routes from the accepted-type
    registry entirely (§7.6, §32.44) -- the composer stops offering them rather than a
    student discovering the gap on upload. So does an engine whose own configuration is
    absent, which is why the two values below are not deployment blockers."""

    ingestion_ocr_endpoint: str | None = None
    """The OCR service's base URL, where the configured engine is a hosted one.

    Provider-agnostic for the reason every other name here is (§30.3): the engine choice is
    settled by a re-runnable gate, and a variable naming one vendor would be a rename waiting
    to happen. For the adopted engine this is the Azure AI Document Intelligence resource
    endpoint, `https://<resource>.cognitiveservices.azure.com/`.

    Unset with a hosted engine configured is **not a broken deployment**: the engine reports
    unavailable, the image and scanned-PDF routes leave the accepted-type registry, and the
    composer stops offering them (§32.44). A local engine ignores it."""

    ingestion_ocr_api_key: str | None = None
    """The OCR service's credential.

    Resolved per request from a reference, never captured as a literal, and never named in
    an error -- errors name this entry point instead (§9.3, §21.1). It is scrubbed from
    every log line and every Sentry event by the credential-field rule in
    `eulen/observability/redaction.py`, which matches on the `key` segment of the name."""

    ingestion_ocr_handwriting_accepted: bool = True
    """Whether the configured OCR engine has cleared §10.3.4's handwriting bar.

    **True, and it took fourteen engines to earn it.** The bar is the *worse* of the two
    languages against a 0.75 floor, because §22.1 makes them equal.
    `azure-document-intelligence` reads Arabic handwriting at 0.793 and English at 0.808,
    so the bar is 0.793 and it clears. Every other engine ever scored failed it --
    the best bar any of the other thirteen reached was `paddleocr-vl`'s 0.680, and the
    previous default measured 0.386.

    The two languages landing within 0.015 of each other is also what distinguishes
    capability from corpus memorisation: an engine trained on the Arabic handwriting set
    would score it far above its English, which is the signature two rejected candidates
    showed and this one does not.

    **The flag is global and the capability is not**, so `runtime.HANDWRITING_CLEARED`
    refuses this at startup for an engine no run has cleared. An operator falling back to a
    local engine and leaving this true would have Eulen claiming a capability that engine
    measured 0.386 on, which is exactly what §7.6 says must never happen."""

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

    Reached over `INFERENCE_BASE_URL` with the same credential, so audio adds **no new
    vendor and no new cost line** -- the same reasoning §32.70 applied to diagrams. Unset
    removes audio from the accepted-type registry (§32.44).

    Not `INFERENCE_MODEL`: transcription and chat are different model families on the same
    endpoint, and one variable naming both would make changing either change the other."""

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
    """The hard ceiling on tool calls across one Deep Research run (§14.4).

    The backstop behind the repeat-tool-reminder: a model that ignores the reminder and
    keeps calling tools must still stop, because a runaway loop spends the student's
    credits directly."""

    deep_research_search_result_budget: int = Field(default=30, gt=0)
    """Hidden, non-model-facing cap on search results merged into one run (§14.4).

    Round-robin merged across queries rather than concatenated and truncated, which is
    what makes this a coverage bound rather than a first-queries-win bound. Not
    disclosed to the model: the tool schema stays stable regardless of what this value
    is tuned to."""

    deep_research_query_budget: int = Field(default=8, gt=0)
    """Hidden, non-model-facing cap on distinct search queries per run (§14.4)."""

    deep_research_output_character_budget: int = Field(default=20_000, gt=0)
    """Hidden, non-model-facing cap on merged tool-result characters per round (§14.4).

    Bounds how much a single round of tool results can grow the run's own context,
    independent of the model's own context budget (§8)."""

    tool_call_timeout_seconds: float = Field(default=25.0, gt=0.0)
    """Cooperative per-tool-call timeout, where a tool does not declare its own (§14.4).

    §14.4 makes per-tool timeouts something "declared by the tool itself rather than
    imposed uniformly"; this is the fallback for a tool that declares none."""

    deep_research_stop_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    """The confidence threshold a Deep Research run stops at (§12.3, §32.47).

    "Unvalidated defaults, not laws" — calibrated against Eulen's own corpora before
    being trusted, separately per language (§12.3). This is the English default; see
    `deep_research_stop_threshold_ar` for Arabic's."""

    deep_research_stop_threshold_ar: float = Field(default=0.7, ge=0.0, le=1.0)
    """Arabic's stop threshold, held separately from English's (§12.3).

    §12.3 requires calibration "separately per language, because the coverage term is
    purely lexical and surface term-frequency is a poor coverage proxy under Arabic
    morphology" — a single shared threshold would silently assume the two calibrate
    alike."""

    deep_research_stop_weight_coverage: float = Field(default=0.4, ge=0.0, le=1.0)
    """The coverage term's weight in §12.3's stop-condition formula."""

    deep_research_stop_weight_consistency: float = Field(default=0.3, ge=0.0, le=1.0)
    """The consistency term's weight in §12.3's stop-condition formula."""

    deep_research_stop_weight_saturation: float = Field(default=0.3, ge=0.0, le=1.0)
    """The saturation term's weight in §12.3's stop-condition formula."""

    deep_research_mach_run_cap_per_5d: int = Field(default=1, ge=0)
    """Mach's "limited" Deep Research allowance, as a run count per rolling 5 days
    (§12.4, §33.2 item 2).

    **This number is not founder-decided.** §33.2 item 2 defers the numeric allowance —
    no longer pending item 1, which closed 2026-09-18 with Elicit removed as a
    dependency, but pending a Deep Research cost re-derived without the seat the weight
    used to amortize — and the implementation plan places the enforcing parameter here as
    "ships configurable" rather than holding the whole tier gate for that re-derivation.
    **A run-count cap rather than a credit-weight cap.** §12.5's original premise — that
    one Deep Research call cost more than Mach's *entire* 5-day general-pool capacity
    (2,579 against 2,376), so a credit-weight gate would have refused every attempt — is
    superseded by the 2026-09-22 re-peg: measured, `credit_weight_deep_research` is 663.132
    against a 1,353-credit Mach 5-day pool, so a run fits that pool with room for about one
    more. The run count is therefore what holds Mach to its decided "limited" access while
    the general pool bounds the spend. Counted independently of the general pool's own
    admission check, both of which a run must pass. **The number itself remains §33.2 item
    2's** — a product allowance — so this default is a placeholder for it rather than a
    calibrated figure.

    **In practice no Mach run is admitted today, and not because of this cap.** A reservation
    must fit *both* windows (most-restrictive-wins, §18.1), and Mach's 5-hour window holds
    416 credits against the run's 663, so every attempt is refused as `exceeds_window` — an
    honest refusal naming the window, rather than a run that could never start (§26.3).
    Resolving it is §33.2 item 2's, alongside the allowance itself; it is recorded in the
    implementation plan's §14."""

    council_panelist_count: int = Field(default=4, gt=0)
    """How many independent agents take Council's first stage (§13.2, §13.5).

    `credit_weight_council`'s ≈9.56-credit weight is modelled as "4 independent agents
    plus 1 synthesis pass at High-reasoning-equivalent cost" (§13.5) — an economics-model
    assumption the implementation must reconcile with rather than diverge from silently.
    This is the reconciling value; changing panelist count without re-deriving the
    weight is exactly the drift §13.5 warns against."""

    scheduled_task_min_interval_minutes: int = Field(default=5, gt=0)
    """The floor on a recurring task's interval, in minutes (§14.2). [DECIDED]

    Prevents a runaway schedule from becoming a self-inflicted denial of service."""

    monitoring_max_consecutive_failures: int = Field(default=3, gt=0)
    """How many consecutive failures a recurring-monitoring task tolerates before it
    self-pauses and notifies (§14.3).

    Not founder-decided upstream — §14.3 requires the behaviour ("self-pauses after N
    consecutive failures") without naming N. Three tolerates one restyled page and one
    transient fetch failure without silencing a task that is still working, while
    stopping short of running indefinitely against a target that has genuinely gone."""

    credit_weight_agent_task: float = Field(default=1.0, gt=0.0)
    """The baseline weight of one agent-task run's own dispatch (§18.9).

    Distinct from the credit weight of whatever the task's *content* turns out to be: a
    parallel-research task that launches a real Deep Research run reserves
    `Action.DEEP_RESEARCH` for that run separately, and this weight covers only the
    lightweight shapes — a monitoring check, a deadline-prep assembly pass — that have
    no dedicated weight of their own. Pegged to a Low-reasoning message because neither
    shape does materially more work than one; recalibrate from the ledger once real
    usage exists, exactly as `credit_weight_auxiliary` was."""

    skill_catalog_max_entries: int = Field(default=40, gt=0)
    """How many skills may appear in one user's region-A catalog (§15.3).

    "A 40-skill catalog at ~30 tokens each is manageable; 40 full bodies loaded eagerly
    would not be" (§15.3) — this is that working figure, not a hard product limit:
    additional skills stay adoptable and invocable, they are simply not all offered in
    one catalog."""

    skill_description_max_characters: int = Field(default=160, gt=0)
    """The bound on a skill's catalog description (§15.3).

    Roughly the ~30-token figure §15.3 costs the catalog at, converted to a character
    ceiling so it can be enforced without a tokenizer call at write time."""

    skill_body_max_characters: int = Field(default=6_000, gt=0)
    """The bound on a skill's full body (§15.1, §15.2).

    Skill content enters region B as ordinary user-role content on invocation (§32.50),
    so this is the same kind of bound §8.4 already places on any other region-B content —
    large enough for a genuinely detailed instruction set, small enough that one skill
    cannot dominate a turn's budget."""

    study_group_invite_ttl_hours: int = Field(default=168, gt=0)
    """How long a study-group invite token stays redeemable (§16.5, §32.55).

    Seven days: long enough that an invite sent before a weekend is still good on
    Monday, short enough that a forgotten invite does not stay a standing liability. A
    single-use, expiring signed token is the decided mechanism (§32.55); this is the
    expiry window, which no upstream document fixes a number for."""

    # ------------------------------------------------ the turn queue, Steer, Stop (§7.9) ---

    turn_queue_max_pending_per_author: int = Field(default=5, gt=0)
    """How many messages one participant may have waiting in one thread's queue (§7.9).

    A queue is shared by everyone in a thread, so one participant filling it would make
    everyone else wait behind them. Five is more than anyone types ahead of an answer
    they have not read yet, and few enough that nobody can monopolise a group's thread."""

    turn_queue_max_pending_per_thread: int = Field(default=20, gt=0)
    """How many messages a thread's queue holds in all (§7.9) — a bound on how far behind
    a new message can start, whoever sent it."""

    turn_heartbeat_seconds: float = Field(default=10.0, gt=0)
    """How often the worker running a turn says it is still alive (§7.9)."""

    turn_stall_seconds: float = Field(default=45.0, gt=0)
    """How long a running turn may go unheard before the sweeper closes it as failed.

    Several heartbeats long, so a slow event loop is never mistaken for a dead worker; a
    turn closed this way is free (§20.5) and the thread's queue moves on."""

    turn_pickup_grace_seconds: float = Field(default=180.0, gt=0)
    """How long a started turn may wait for a worker to pick it up before it is closed as
    failed — the case of a dispatch the broker lost, which no heartbeat can report."""

    interactive_worker_max_jobs: int = Field(default=200, gt=0)
    """How many turns one interactive worker runs at once (§24.2).

    A turn is I/O the whole way through, and the provider bound is §20.2's admission
    control in Redis, not this; the number bounds one process's memory, not throughput."""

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

    reference_manager_import_max_entries: int = Field(default=2_000, gt=0)
    """Ceiling on entries imported in one sync job (§16.1).

    A bound on how much one asynchronous job writes in one run, not a Library size
    limit — a student with a larger Zotero collection simply needs a second sync to
    reach the rest of it. Without a ceiling, one student's oversized library becomes an
    unbounded job on the shared `long_running` queue (§24.1)."""

    library_upload_document_max_bytes: int = Field(default=200_000_000, gt=0)
    """Per-file cap on a Library upload (§16.1, §7.6).

    The same figure `DOCUMENT_MAX_BYTES` fixes for a chat attachment
    (`eulen/knowledge/ingestion/registry.py`) — a Library upload runs through the same
    pipeline at the same cost, so a second, different number here would be a distinction
    with no underlying difference to justify it."""

    diagram_max_characters: int = Field(default=20_000, gt=0)
    """Bound on a diagram specification's length — Mermaid or chart, in a Writer document,
    a chat answer or a report — before it is even parsed (§16.4.1, §32.70).

    A diagram is output tokens from a model already serving the turn, and a
    specification this large is not a diagram a client can usefully render regardless of
    whether it is syntactically valid — the bound exists to fail obviously oversized
    input before spending a parse on it."""

    diagram_render_browser_url: str | None = None
    """Playwright-server endpoint of Eulen's diagram browser, which draws a Mermaid diagram
    for DOCX, PDF and PPTX export embedding (§16.4.1).

    In production, the private `diagram-browser` service (`deploy/diagram-browser/`):
    `ws://diagram-browser.railway.internal:3000/<DIAGRAM_BROWSER_TOKEN>`. The path is the
    service's shared secret — it refuses any other — so the value is a credential and is
    scrubbed from every log line (`eulen/observability/logging.py`). Set on
    `worker-long-running`, the one process that renders exports.

    **Deliberately its own variable, and never `BROWSER_CDP_URL`'s browser.** §10.9's fetch
    ladder sends a hosted browser to *external* pages a turn chose; this one runs only a
    page Eulen itself constructs, from the private network. The two share no protocol, no
    policy and no trust boundary — and a browser on the private network must never be
    handed an arbitrary external page.

    Absent — a development machine, or the service down — means Mermaid export-embedding is
    unavailable, never an error (§32.44): the export carries the diagram's labelled
    specification instead, and a client still draws it in chat and Writer. A chart needs no
    browser and is always embedded."""

    diagram_render_timeout_seconds: float = Field(default=10.0, gt=0.0)
    """Ceiling on each step of a Mermaid render, in seconds — connecting and loading
    Mermaid, then each diagram. A diagram that has not been drawn by then ends the
    session, and it and every diagram after it embed as their source rather than leave
    a worker hanging."""

    document_content_max_bytes: int = Field(default=2_000_000, gt=0)
    """Bound on one Writer document's serialised `content` (§16.2, §32.54).

    Two megabytes of structured JSON is a very long document — well beyond what a
    single sitting produces — and the bound exists for the reason `fetch_max_bytes` does:
    an unbounded write is an unbounded allocation and an unbounded row, whichever student
    or assistant edit happens to produce it."""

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
