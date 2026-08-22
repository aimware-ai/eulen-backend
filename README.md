# eulen-backend

Seed repository for **Eulen**, the Track B backend project of Aimware Labs.

## Status

**Phases 1, 2 and 3 of `EULEN_BACKEND_IMPLEMENTATION_PLAN.md` are
implemented.** Phase 1 built the foundation, toolchain and deployable skeleton —
a typed, tested, observable FastAPI service. Phase 2 added the persistence
spine: Postgres with pgvector through SQLAlchemy 2.x async and Alembic, Redis
with its five key-prefix roles, private S3-compatible object storage with
content-addressed uploads and short-lived presigned reads, and the durable
due-work table the scheduler claims from. Vendor portability is enforced by
test rather than by intention.

Phase 3 added identity and the deny-by-default boundary every later phase
depends on:

- **Identity behind an interface** (§5.2) — a bearer token verified for
  signature, expiry, audience and issuer against a JWKS endpoint, with
  `users.id` an Eulen-owned UUID and the provider's subject isolated in
  `user_identities`. Supabase Auth is the launch implementation, and a test
  proves a second implementation resolves the same account.
- **Deny-by-default authorization** (§5.3) — one dependency per request,
  required by every route outside a reviewed `PUBLIC_PATHS` constant, with a
  sweep over the application's real route table holding that true as later
  phases mount routers.
- **The optional, non-blocking profile** (§5.4) — every field independently
  optional on one PATCH, no completion flag and no step order, with free-text
  university and major resolved onto reference entities by alias or stored as
  an uncurated one.
- **Abuse controls** (§6) — the email-verification gate, the disposable-domain
  signal and its scheduled refresh, correlated device signals with §6.3's
  escalation ladder, server-side Turnstile at the checkpoint, and Redis-backed
  per-user rate limiting.
- **§4.6's account soft delete**, and §5.6's fixed, bilingual
  `profile.context_changed` acknowledgement — never a model call.

Two things ride along because the phases that cause them are here: the
`outbound_events` outbox (§23.3) receives `user.registered` and
`abuse.flag_raised` in the transaction that causes each, and the first worker
job — §5.1's list refresh — puts the `scheduled` queue into service.

There is still no model call and no subscription state; those arrive with
Phases 5 and 4.

Alongside the service, the repository holds the decision and specification
documents that define Eulen — competitive research, the product/UX blueprint,
Eulen's voice specification, the memory architecture, the unit-economics
model, the backend architecture and the twelve-phase implementation plan —
plus one executable Python package (`economics/`) that makes the economics
model runnable and testable.

## What is Eulen

Eulen is the bilingual (English/Arabic) AI-powered study and research
assistant Aimware Labs is building for Track B, aimed primarily at Jordanian
and Levantine university students and academics. It is a separate product
and a separate backend from Track A's marketing-site backend
(`aimware-backend`) — no code, schema, or domain model is shared between the
two; the only link between them is a one-way analytics feed that Track A
consumes for internal reporting.

## Running the backend

Python 3.13 and [`uv`](https://docs.astral.sh/uv/) are the only prerequisites.

```bash
uv sync                                  # create the environment from uv.lock
uv run pre-commit install                # lint, types and hygiene at commit time
uv run uvicorn eulen.main:create_app --factory --reload
```

A fresh checkout runs with **no environment configured at all**. Every external
dependency is optional in the `local` profile, so `GET /health` returns `alive`
and `GET /health/ready` reports all three dependencies as `not_configured`
rather than failing. Production is the opposite: it refuses to boot without
`DATABASE_URL`, `REDIS_URL`, `INFERENCE_API_KEY`, both Stripe secrets and
`TRACK_A_SHARED_SECRET` (`config/production.py`).

To run against real services, put the credentials in a gitignored `.env` and let
`uv` put them in the environment. The settings layer deliberately does **not**
read `.env` itself — a second configuration source that the blank-value rule
does not cover would be a hole in that rule (§32.66):

```bash
uv run --env-file .env alembic upgrade head          # the release step (§30.4)
uv run --env-file .env uvicorn eulen.main:create_app --factory --reload
uv run --env-file .env python -m eulen.scheduler          # the due-work dispatcher
uv run --env-file .env python -m eulen.worker scheduled   # the scheduled-queue worker
```

The worker takes its queue as an argument rather than from the environment: one
process consumes one queue (§24.2), and which one is a fact about the command
that ran rather than configuration a deployment can get wrong silently. A queue
no phase has put jobs on refuses to start and says so.

### The authorization boundary

Every request outside `PUBLIC_PATHS` resolves one principal, once, through
`eulen/accounts/dependencies.py`. In order: verify the bearer token against the
cached JWKS, rate-limit on the verified subject, then read the database — so a
flood costs a signature check against a cached key rather than a connection from
the pool, and an unauthenticated flood cannot spend a real student's budget by
guessing their subject. No network call happens inside a transaction: §6.3's
ladder is one short read, Turnstile is verified with nothing open, and the
account is created in a second transaction.

The security boundary is application code, not RLS (§32.21) — which is only
worth anything if the same tests that exercise the endpoints exercise the
boundary. `tests/eulen/accounts/test_authorization.py` walks the application's
real route table and asserts, per route, that it declares the dependency and
that it answers `401` without one. A route added in a later phase is covered the
moment it is mounted; one deliberately left public has to be added to
`PUBLIC_PATHS`, which is a constant in the authorization module and therefore
appears in the diff of whoever opens the hole.

### Bilingual by construction

§22.1 makes English and MSA equal, not primary-and-afterthought. Every
user-visible string this backend emits lives in `eulen/accounts/copy.py` as a
`LocalisedText`, which requires both languages — so there is no way to declare a
string while writing only one of them — and is resolved by
`users.preferred_language`, falling back to `Accept-Language` only where no
account exists yet. `tests/eulen/accounts/test_copy.py` holds the whole set to
the voice rules of `EULEN_VOICE.md` §4.4 and §5: no exclamation marks, no
institutional "we", no growth-marketing verbs, no placeholder text, and no
internal disclosure.

### The persistence layer

| Store | Reached by | Notes |
|---|---|---|
| Postgres + pgvector | SQLAlchemy 2.x async over `asyncpg`; Alembic for migrations | Standard PostgreSQL plus `pgvector` and nothing else. No vendor extension, no PostgREST, no vendor client, no database function as application logic, and RLS is not the authorization boundary — each asserted in `tests/eulen/data/test_portability.py` |
| Redis | `redis` over the standard wire protocol, TLS in production | Five key-prefix roles under one `eulen:` namespace; every cached value carries a required, positive TTL |
| Object storage | `boto3` against any S3-compatible endpoint | Private bucket, presigned reads expiring in 300s, content-addressed by SHA-256 so a fork shares its parent's objects rather than copying them |

`DATABASE_URL` is normalised rather than dictated: whatever scheme the host
emits (`postgres://`, `postgresql://`, with or without `?sslmode=`) is rewritten
onto `asyncpg` with the connect arguments it implies, so the string a platform
generated works unchanged. That is what makes "the database moves on a
connection string" (§32.67) true in practice rather than on paper.

Tests run against **real** Postgres, Redis and object storage (§29.3) — never
stubs. Each run creates a throwaway database, migrates it from nothing, and
drops it at the end, so `alembic upgrade` against an empty database is a tested
path on every run. A missing service skips rather than fails; the coverage floor
is what stops a silent skip in CI passing as a green build.

The gates, each of which also runs in CI:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                              # --strict
uv run python -m tools.model_experience  # the §9.8 declaration rule
uv run coverage run -m pytest && uv run coverage report
```

## Deploying

Railway, with the Nixpacks builder (`railway.json`). `.python-version` pins
3.13 and `uv.lock` is committed, so the build resolves exactly what CI tested.

`Procfile` declares all four process roles of §30.1 — `api`, `worker`,
`scheduler`, `ingest` — with one worker entry per queue class, since the classes
exist to be scaled against each other (§24.2). `api`, `scheduler` and
`worker-scheduled` are live; `scheduler` is verified to start by an actual
subprocess test. The remaining worker queues and `ingest` stay commented for the
reason they always did: an entry pointing at something that cannot start is a
crash loop, not a placeholder, and ARQ raises at construction on an empty
registry. That is asserted in `tests/eulen/test_worker.py` rather than described
in a comment — the test derives the live entries from the job registry, so a
phase that adds a job to an idle queue and forgets its `Procfile` line fails the
build. `ingest` arrives in Phase 9.

Migrations run as a **release step, never at boot** (§30.4): `railway.json`
sets `preDeployCommand` to `alembic upgrade head`. Every migration is
backward-compatible with the previous application version — expand, migrate,
then contract in a later release — so rolling back the code never needs a
down-migration against live data.

Variables the `api` service needs on the first deploy:

| Variable | Value |
|---|---|
| `EULEN_ENV` | `production` — the profile is never inferred, and an unset value falls back to `local` |
| `SENTRY_DSN` | The project DSN. Scrubbing is configured unconditionally at initialisation (§21.7), so there is no follow-up step |
| `SENTRY_RELEASE` | Optional; attaches an error to a specific deploy |
| `DATABASE_URL`, `REDIS_URL`, `INFERENCE_API_KEY`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `TRACK_A_SHARED_SECRET` | Required — the process exits during settings construction without them, naming all that are missing in one error. They are required so that a deployment cannot silently be missing one later, whether or not the phase deployed today reads them |
| `IDENTITY_ISSUER`, `IDENTITY_JWKS_URL`, `IDENTITY_AUDIENCE` | The OIDC coordinates of the identity provider (§5.2). Not narrowed to required, because a deployment without them is one nobody can sign in to rather than one that silently misbehaves — the failure names itself on the first request |
| `TURNSTILE_SECRET_KEY` | Cloudflare Turnstile's server-side key (§6.1). Absent means §6.3's challenge rung cannot be satisfied, which is the safe direction: configuration is not availability, and its absence is not a pass |
| `DISPOSABLE_DOMAIN_LIST_URL`, `DISPOSABLE_DOMAIN_REFRESH_HOURS` | Where §5.1's maintained blocklist comes from and how often it refreshes. Both carry documented defaults; the list is a signal, never a rejection |
| `ABUSE_*_THRESHOLD`, `ABUSE_CORRELATION_WINDOW_HOURS`, `RATE_LIMIT_PER_USER_PER_MINUTE` | §6.3's ladder and §6.4's limit, as configuration with documented defaults — §6.3 names its thresholds and numbers none of them, so tuning against measured abuse is a configuration change rather than a deploy |

`railway.json` points the deploy health check at `/health/ready`. That became
the better target once Phase 2 registered real Postgres, Redis and
object-storage probes: an instance that cannot reach its database should not
take traffic. A configured-but-failing dependency returns `503`, so a degraded
instance leaves rotation without anything having to parse JSON.

## Repository contents

### The backend service — `eulen/`, `config/`, `tests/`, `tools/`

`eulen/` is the application: a modular monolith whose eleven packages are
§1's eleven functional areas, so the architecture is legible in the directory
tree, plus two cross-cutting packages the eleven use rather than belong to —
`eulen/observability/`, the logging, redaction, error-reporting and health
layer they all emit through, and `eulen/data/`, the Postgres, Redis and
object-storage layer they all store through. Neither holds domain code, and the
dependency direction for both is one-way, held by test.

The process roles that are not the API sit beside them as top-level modules:
`eulen/main.py` (`api`), `eulen/worker.py` (`worker`) and `eulen/scheduler.py`
(`scheduler`).

`config/` holds settings and never domain code: four profile modules
(`base` / `local` / `test` / `production`) declaring every environment
variable the backend reads, with provider-agnostic names and a blank value
treated as an error rather than as an unset one.

`tests/` mirrors the packages it covers. `tools/` holds checks that run
against the repository rather than in the service — currently the
`## Model Experience` lint rule, which requires any module contributing
model-visible content to state what text it puts in front of the model, what
that costs, and whether it invalidates prefix-cache reuse.

### `EULEN_UX_BLUEPRINT.md`

The authoritative product and UX blueprint — Point A (first contact) through
Point Z (long-term retention). Covers Eulen's identity and positioning,
target users, value proposition, information architecture (Chat, Library,
Writer, Dashboard), end-to-end user journeys, core interaction patterns
(citation/grounding UX, deep-research escalation, memory), the full feature
set including agent tasks and skills, pricing/limits/entitlement UX, and
retention mechanics. Built directly on top of `AIMWARE_CONCEPT.md` §4 —
every `[DECIDED]` item there is a hard constraint here, every `[OPEN]` item
stays explicitly open (see the blueprint's own §14) rather than being
silently resolved. This is the document the backend implementation plan is
built from.

### `EULEN_BLUEPRINT_AUDIT.md`

The skeptical, evidence-based self-audit of the blueprint — every substantive
claim classified against what is genuinely settled, what is a reasonable but
unconfirmed inference, and what was a real fork picked silently. Each fork it
surfaced carries the founder decision that resolved it and the blueprint
section that now specifies it.

### `EULEN_VOICE.md`

Eulen's own voice and character specification, founder-authorized to
supersede `AIMWARE_VOICE.md` §5.6 for Eulen's product surfaces specifically.
Defines Eulen as a first-person character — precision drawn from Elicit,
quiet credibility drawn from Anara — distinct from Aimware Labs' own
institutional marketing voice, while carrying forward the genuinely
essential constraints (no internal disclosure, no demographic address, no
fabricated claims, no named-competitor comparisons, humor-free failure
states). `AIMWARE_VOICE.md` remains fully authoritative for Track A and for
how the lab itself talks.

### `EULEN_MEMORY_ARCHITECTURE.md`

The contextual memory layer's architecture: a structured-fact-primary,
vector-secondary hybrid built bespoke on Supabase Postgres, with the storage
schema, the LLM-mediated ADD/UPDATE/DELETE/NOOP lifecycle, precedence
handling, retrieval bounds, reliability posture, and the write-path security
boundary. Synthesized from the five memory research passes in `doc/`.

### `EULEN_UNIT_ECONOMICS.md`

The unit-economics model: real inference cost per interaction, per-action
credit weighting, the expected usage distribution, the dual-window credit
allowances, the Jordan growth and concurrency model, and the institutional
volume-discount schedule. Carries the live per-tier 5h/5d credit values and
points at `economics/` for anything re-derivable.

### `EULEN_COMPETITIVE_LANDSCAPE.md`

Synthesis document drawing together six independent competitor research
passes (Perplexity, Elicit, Anara, SciSpace, Consensus, Paperguide). Surfaces
cross-competitor patterns relevant to Eulen's design — including citation
grounding as the near-universal trust mechanism, retrieval-before-generation
as an architectural commitment, the absence of any reasoning-depth toggle
across the entire category, credit-metering failure modes, and Arabic/RTL
support as unclaimed market territory. This is the entry point into the six
underlying reports, which carry more citation-level detail than is
reproduced here.

### `PRICING_PSYCHOLOGY_REPORT.md` and `APP_RETENTION_PSYCHOLOGY_PLAYBOOK.md`

Two distillations of single, unverified social-media source material —
pricing/paywall psychology and retention psychology respectively. Both are
directional inspiration only, subordinate to decided architecture and to the
honesty standard `CLAUDE.md` §1 sets, and each carries its own provenance
caveat.

### `economics/`

An executable, tested Python package (`eulen_economics`) that makes
`EULEN_UNIT_ECONOMICS.md`'s methodology runnable: action costing, dual-window
bucket enforcement, tier derivation, usage distributions, Monte Carlo
population simulation, peak-concurrency estimation, the Jordan growth model,
and the institutional discount sweep — all driven by one swappable, immutable
`EulenEconomicConfig`. `python run.py` regenerates
`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md`, the generated report
carrying the live numbers. See `economics/README.md`.

### `doc/`

Sixteen underlying research reports. Six are the competitor passes feeding
the synthesis above; the rest cover the knowledge layer, the inference
provider comparison, usage limits and forecasting, and the memory-layer
evaluations.

**Competitor research:**

- **`PERPLEXITY_RESEARCH.md`** — Perplexity's positioning as a general-purpose
  "answer engine" that expanded into Deep Research, Labs, Spaces, and the
  Comet agentic browser; citation UX, pricing, and student go-to-market
  strategy.
- **`ELICIT_RESEARCH.md`** — Elicit, which is more than a competitor: Eulen
  invokes the real Elicit product natively as a conditional research tool.
  Covers its multi-tool workflow structure, quote-anchored citation model,
  MCP server, and an independent finding that Elicit's real-world search
  recall falls well short of its own marketed benchmarks.
- **`ANARA_RESEARCH.md`** — Anara, the founders' named UI/UX reference point.
  Covers its library/workspace interaction model, per-query
  Library/Web/Auto retrieval-scope toggle, and citation-grounded writing.
- **`SCISPACE_RESEARCH.md`** — SciSpace, a breadth-first platform spanning
  search, writing, formatting, detection, paraphrasing, and podcasts.
  Covers its credit-metering system and a documented failure mode where a
  single task can consume a month's budget.
- **`CONSENSUS_RESEARCH.md`** — Consensus, notable for a disciplined
  retrieval-before-generation architecture and a layered trust structure
  (Consensus Meter, synthesis, per-paper snapshot, verbatim source).
- **`PAPERGUIDE_RESEARCH.md`** — Paperguide, the closest audience overlap
  with Eulen's student base, but now showing visible tonal and pricing drift
  toward an enterprise pharma/HEOR audience — treated as a cautionary
  example of audience drift.

**Knowledge layer and inference:**

- **`ACADEMIC_SOURCE_RESEARCH.md`** — the academic/scientific source stack:
  which corpora and APIs are actually reachable, at what price, under what
  licence, plus the credibility-signal and retraction-exclusion options
  available for free.
- **`INFERENCE_PROVIDER_COMPARISON.md`** — the managed-provider comparison
  behind Eulen's standing inference arrangement: real per-token pricing,
  throughput and uptime telemetry, and the model/provider recommendation.

**Usage limits and forecasting:**

- **`USAGE_LIMIT_RESEARCH.md`** — the dual rolling-window enforcement
  algorithm, and the first cost model built against it.
- **`USAGE_FORECASTING_METHODOLOGY.md`** — how to estimate a usage
  distribution before launch: heavy-tailed shape, P95:P50 ratios, seasonal
  academic-calendar timing, and the aggregate/concurrency method.
- **`COMPARABLE_USAGE_BENCHMARKS.md`** — real comparable-product usage
  benchmarks (large conversation-log datasets, tutoring studies, and
  OpenAI's own telemetry-tuned rolling-window rate limit) used to
  stress-test the credit allowances.

**Memory layer:**

- **`MEMORY_BEST_PRACTICES_RESEARCH.md`** — a first-principles survey of
  production memory architectures (MemGPT/Letta, Mem0, Zep/Graphiti,
  Anthropic's memory tool, ChatGPT's saved memories).
- **`MEMORY_EVAL_TENCENTDB_AGENT_MEMORY.md`**, **`MEMORY_EVAL_LANGCHAIN.md`**,
  **`MEMORY_EVAL_LLAMAINDEX.md`**, **`MEMORY_EVAL_VLLM.md`** — four
  independent technical evaluations of candidate frameworks, each read at
  source-code level where documentation was ambiguous. All four feed
  `EULEN_MEMORY_ARCHITECTURE.md`.

### `CLAUDE.md`

Governing instructions for how an agent works on Eulen, merging four layers
under one stated precedence order: Eulen's already-decided architecture,
simplicity as the default lens, growth/retention and pricing psychology, and
engineering discipline. The product and design principles are adapted from
Steve Jobs–style design philosophy — simplicity first, starting from the user
rather than the technology, questioning defaults rather than just polling
users, sweating the details, and preferring coherence over fragmentation.
