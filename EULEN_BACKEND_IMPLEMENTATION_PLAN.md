# Eulen — Backend Implementation Plan

**Status:** Finalized implementation plan
**Applies to:** The Eulen backend (`eulen.ai`) — Delivery Track B, as architected in `EULEN_BACKEND_ARCHITECTURE.md`
**Scope:** **Backend only.** No frontend, no mobile, no desktop, and no non-engineering operational workstream is sequenced here. Where the backend consumes something produced outside it, that thing is an **external dependency** (§0.5), never a phase.
**Document role:** This document sequences `EULEN_BACKEND_ARCHITECTURE.md` into twelve implementation phases. **It introduces no architecture of its own.** Where the two documents touch the same subject they are kept in exact agreement, and the architecture document remains authoritative. If this plan appears to decide something the architecture does not, that is a defect in this plan.

---

## 0. How to use this document

### 0.1 What each phase specifies

| Field | Meaning |
|---|---|
| **Establishes** | What exists after this phase that did not before |
| **Depends on** | Phases that must complete first, and why — not a courtesy ordering |
| **Scope** | The deliverables, each traced to an architecture section |
| **Provisioning** | Third-party accounts, contracts and services this phase requires. Per founder direction, provisioning happens **at the stage that needs it**, not up front |
| **Verification** | How the phase is known to be done. Every phase gates on tests, not on a demo |
| **Explicitly not in this phase** | Stated where a reader would reasonably expect something to be here |

### 0.2 Launch scope

**Everything in the tier matrix ships before launch.** **[DECIDED — founder, 2026-08-21]** There is no staged feature rollout, no Idle-and-Plus-first release, and no closed beta phase in this plan. Every capability in `AIMWARE_CONCEPT.md` §4.9.2 and `EULEN_UX_BLUEPRINT.md` §10.2 — including the Max-tier agentic layer, Council, study groups and Eulen's own skill library (§32.112: Eulen writes every skill, every plan has them all, and no student creates one) — is in scope for the first shippable release.

The direct consequence, stated once: **Phases 10 and 11 are not deferrable.** Under a core-first launch they would be, which is why the scope decision is recorded here rather than assumed.

### 0.3 Sequencing principle

**Phases are ordered by dependency, never by calendar.** No launch date or deadline exists for either track (`AIMWARE_CONCEPT.md` §2.3), so nothing here carries a duration, an estimate, or a date. A phase is done when its verification passes.

Two ordering rules are load-bearing and hold throughout:

1. **Nothing calls the inference provider before metering exists.** Phase 4 precedes Phase 5 so that no model call is ever made on an unmetered path. Building inference first and retrofitting metering would mean an unbounded-cost window during development and a settle path added after the fact to code that never expected one.
2. **Nothing user-facing is built before the entitlement resolver exists.** Every capability is deny-by-default and tier-gated (§5.3), so the resolver is a Phase 3/4 primitive rather than a per-feature concern.

### 0.4 Standing conventions, binding on every phase

Established in Phase 1, and every later phase extends rather than re-litigates them:

- **Every new module contributing model-visible content carries a `## Model Experience` block** stating what text it puts in front of the model, what that costs, and whether it invalidates prefix-cache reuse. Lint-enforced (§9.8, §32.36).
- **Auxiliary model calls append, never prepend** (§9.4, §32.32). Any phase adding a model call inherits this.
- **Every model call declares a `purpose`** from the closed enum and is recorded in the cost ledger (§9.4, §25.2).
- **Migrations are expand-migrate-contract** — every migration is backward-compatible with the previous application version, so rollback never needs a down-migration against live data (§30.4).
- **Tests mirror the package they cover.** Deliberate absences are documented rather than left as gaps.
- **`mypy --strict` and `ruff` gate every merge** from Phase 1 onward (§29.1).

### 0.5 External dependencies — consumed, not built

**One** thing this backend depends on is produced outside it. It is not a phase, it is not on the critical path, and it does not block launch. **The Elicit commercial agreement was the second, and it is gone: the founder removed Elicit as a dependency and as a candidate on 2026-09-18** after it never answered the Enterprise-plan enquiry, and its remaining plans do not meet Eulen's production requirements. Nothing is waiting on it.

| External dependency | Produced by | Consumed by | Blocking? |
|---|---|---|---|
| **The book-library scanning operation** — physical textbook acquisition from Jordanian universities, in-house manual scanning university by university, and the legal clearance that gates it (`AIMWARE_CONCEPT.md` §4.3.1, §4.3.2) | Aimware operations, outside engineering | **Phase 9**, which builds the pipeline that ingests whatever the operation has produced | **No.** §10.1.1's source-priority hierarchy makes an absent or incomplete book library ordinary fallback rather than failure. Phase 9 ships a working pipeline against whatever corpus exists — including none |

**Legal clearance for scanned material is handled and is not an engineering concern.** **[DECIDED — founder, 2026-08-21]** Phase 9 still implements the `licence_cleared_at` gate (§10.3.1) because it is a schema-enforced correctness mechanism, not a project dependency.

### 0.6 What is deliberately absent from this plan

- **Any frontend work.** The web client, and later the native mobile and desktop clients, consume the API in §26. Their construction is a separate effort.
- **The book-library scanning operation itself** (§0.5).
- **Team structure, ownership, and role division** — explicitly out of scope upstream (`AIMWARE_CONCEPT.md` §1.4, §2.1). This plan therefore assumes no particular parallelism and orders phases as if executed in sequence. Phases that *can* run in parallel are marked, but nothing depends on that.
- **Any new architecture.** See the document role above.

---

## Phase map

| # | Phase | Establishes |
|---|---|---|
| 1 | Foundation, toolchain & deployable skeleton | A deployable, typed, tested, observable empty service |
| 2 | Data layer & portability spine | Postgres/pgvector, Redis, object storage — with vendor portability enforced |
| 3 | Identity, accounts, onboarding & abuse prevention | Who a user is, and the deny-by-default authorization boundary |
| 4 | Subscriptions, entitlements, metering & the cost ledger | What a user is allowed to do, what it costs, and who pays |
| 5 | Inference layer, admission control & saturation | The first model call, correctly metered and correctly queued |
| 6 | Conversation, context assembly, memory & streaming | A complete, ungrounded chat turn, end to end |
| 7 | Retrieval, grounding & the citation guarantee | Grounded answers with verified citations |
| 8 | External sources & the retrieval-side security boundary | Every source rung beneath the book library, safely fetched |
| 9 | Ingestion — attachments, and consuming the book library | Documents becoming retrievable chunks |
| 10 | Agentic capability — Deep Research, Council, agent tasks, skills | The Max-tier layer |
| 11 | Workspace — Library, Writer, artifacts & export | What a student produces and takes away |
| 12 | Retention surfaces, analytics & launch readiness | Dashboard, the Track A feed, §32.72's cost `activity` dimension, and the gates that permit go-live |

---

## Phase 1 — Foundation, toolchain & deployable skeleton

**Establishes.** A FastAPI service that deploys, reports health, logs correctly, and refuses to merge untyped or unlinted code. Nothing domain-specific.

**Depends on.** Nothing.

**Scope.**
- Repository layout: `config/` (settings only, never domain code) and `eulen/` application packages registered from the start, so the functional-area boundary in §1 is legible in the directory tree.
- `uv` project, committed lockfile; `ruff`, `mypy --strict`, `pytest` + `pytest-asyncio` + `factory_boy` + `coverage`; `pre-commit` wiring lint, types and hygiene (§29.1, §32.2).
- Settings: four modules (`base`/`local`/`test`/`production`) with `pydantic-settings`. `base` declares every environment variable the backend will ever read. **Production requires `DATABASE_URL`, `REDIS_URL`, the provider key, Stripe secrets and the Track A shared secret and refuses to boot without them**; local/test may take documented fallbacks. **A blank value is never treated as unset.** Variable names are provider-agnostic (§30.3, §32.66).
- Structured JSON logging with a request/generation correlation id, and **redaction applied at the logging boundary rather than at call sites** (§25.1).
- `/health` (liveness) and `/health/ready` (dependency readiness), where readiness distinguishes **"not configured" from "configured but failing"** (§25.5).
- Sentry, with PII and credential scrubbing configured **before first deploy**, not after (§21.7, §32.17).
- GitHub Actions: lint → type-check → test → build, gating merges.
- Railway deployment of the empty service, plus the `Procfile` process definitions for the four roles (`api`, `worker`, `scheduler`, `ingest`) even where three are not yet implemented (§30.1).
- The `Model Experience` lint rule (§0.4), active from the first module that could violate it.

**Provisioning.** Railway; Sentry; GitHub repository and Actions.

**Verification.**
- CI green on an empty service; `mypy --strict` clean.
- The service boots locally with no external services configured, and **fails to boot in production configuration with a required variable missing** — asserted by test, not by inspection.
- A blank-vs-unset settings test.
- Readiness returns the three-state distinction correctly against a deliberately unconfigured dependency.
- Deployed instance reachable and reporting healthy.

**Explicitly not in this phase.** Any database, any model call, any authentication.

---

## Phase 2 — Data layer & portability spine

**Establishes.** Every persistence primitive, with vendor portability enforced by construction rather than by intention.

**Depends on.** Phase 1 (settings, logging, CI).

**Scope.**
- Postgres with `pgvector`, via **SQLAlchemy 2.x async** and **Alembic**. Base model conventions: `created_at` on every table, indexed `user_id` on every user-scoped table (§4.2).
- **The portability constraints of §32.67, enforced and tested:** standard PostgreSQL and pgvector only; **no vendor extensions, no PostgREST, no vendor client library, no database function used as application logic**, and **RLS is not the authorization boundary** (§32.21). A test asserts the migration set applies cleanly to a plain Postgres instance carrying only `pgvector` — this is what makes "portable to any managed Postgres" a fact rather than a claim.
- Redis (TLS, `rediss://`) with the five key-prefix roles reserved: job queues, credit buckets, admission control, generation streams, application cache. **Every cached value carries an explicit TTL** (§4.4).
- Object storage: S3-compatible via `boto3` on Cloudflare R2, **private buckets, short-lived presigned reads (default 300s)**, the four key prefixes (`att/`, `page/`, `exp/`, `tmp/`) with their lifecycle rules, and **content-addressing by SHA-256** so forks and duplicate uploads share one object (§4.3, §32.5, §32.22).
- **ARQ** worker and the **Postgres-backed scheduler dispatcher** skeletons — the durable due-work table with `FOR UPDATE SKIP LOCKED` claiming, safe under two replicas (§24, §32.7, §32.8). No jobs yet; the mechanism only.
- Migration discipline: expand-migrate-contract, run as a release step rather than at boot (§30.4).

**Provisioning.** Railway Postgres (the pgvector template; any equivalent managed Postgres); Railway Redis on the private network (§32.6); Cloudflare R2.

**Verification.**
- Migrations apply and roll back cleanly against a real Postgres in CI, and against a **plain** Postgres to prove portability.
- Redis and object storage exercised against real services in CI, not stubs (§29.3).
- Presigned URL expiry asserted; a bucket-level public-read attempt fails.
- Content-addressing test: the same bytes uploaded twice produce one object.
- Scheduler claiming is safe under concurrent dispatchers.

**Explicitly not in this phase.** Domain tables beyond base conventions. Those arrive with the phases that own them.

---

## Phase 3 — Identity, accounts, onboarding & abuse prevention

**Establishes.** Who a user is, and the deny-by-default boundary every later phase depends on.

**Depends on.** Phase 2 (persistence).

**Scope.**
- The **`IdentityProvider` interface** — bearer token in, `(provider, subject, email, email_verified)` out, verified against a JWKS endpoint. Standard OIDC, not a vendor mechanism. **Supabase Auth is the launch implementation** (§5.2, §32.4).
- `users` with an **Eulen-owned UUID primary key**, and `user_identities` mapping `(provider, provider_subject)` — the two properties that make the identity provider swappable (§32.67). Lazy row creation on first authenticated request.
- **Deny-by-default authorization**: one dependency resolving `(user, subscription, entitlements)` per request, required by every route except `/health` and the Stripe webhook. Entitlement checks are never client-trusted (§5.3).
- Profile: `PATCH /v1/me/profile` with every field independently optional. **No onboarding state machine, no completion flag, no server-enforced step order** (§5.4, §32.24). `universities` / `majors` reference entities with alias resolution and an unresolved-value path.
- Institutional-email detection: disposable-domain blocklist with a scheduled refresh, plus the institutional-pattern heuristic. **Neither blocks registration**; a disposable hit is an abuse signal only. Detection unlocks nothing and is never surfaced (§5.1).
- Role handling: a single field read later by the prompt assembler, **appearing in no authorization check and nowhere in the metering path** (§5.5).
- Abuse controls: **Cloudflare Turnstile** at signup/reset/checkpoints; the **email-verification gate**, where unverified accounts may sign in but **may not consume credits**, with distinct copy from a usage block; `device_signals` correlation with the escalation ladder (§6.1–§6.3, §32.16).
- Rate limiting, Redis-backed so limits hold across processes: strict on auth-adjacent endpoints, generous per-user elsewhere, deliberately high on webhooks (§6.4).
- `profile.context_changed` signal on university/major change — **a fixed, voice-reviewed string, not a model call** (§5.6, §32.25).
- Account soft-delete (§4.6).

**Provisioning.** Supabase Auth, self-hosted as its own Railway service from `vendors/supabase_auth/` (the provider applications for Google, Facebook, Apple, Microsoft and X, and the variables in that runbook's §2); Cloudflare Turnstile; Resend for transactional email.

**Verification.**
- Every route rejects unauthenticated access; a per-endpoint authorization test suite, since §32.21 makes application code the security boundary.
- An unverified account is blocked from credit consumption with the correct distinct error.
- Profile fields are independently optional — a PATCH of any single field succeeds with all others absent.
- Turnstile verification failure emits the correct abuse signal.
- Identity-provider swap test: a second stub implementation of the interface authenticates the same `users` row through `user_identities`.

---

## Phase 4 — Subscriptions, entitlements, metering & the cost ledger

**Establishes.** What a user may do, what it costs, who pays, and the ledger that will later prove whether the credit model is real. **Nothing calls a model until this exists** (§0.3).

**Depends on.** Phase 3 (identity, entitlement resolver).

**Scope.**
- **Subscriptions and billing.** Stripe as sole processor; Idle/Plus/Pro/Max; **annual and monthly at launch with annual defaulted**; prices and daily-equivalents exposed as computed values so a price change needs no client release (§19.1–§19.3).
- Stripe webhook receiver following the Track A discipline exactly: **verify → persist the raw envelope synchronously (one indexed insert) → 200 → dispatch to a worker.** Idempotent on Stripe event id; **unknown event types stored and acknowledged, never rejected** (§19.2).
- **Two credit pools** (§18.2): the general pool (text, attachments, Council, Deep Research) and the **separate web-search quota**, both enforced by the same token-bucket mechanism over the same 5h/5d windows, surfaced as two independent budgets.
- **Token buckets** (§18.4): two per pool per user, continuous refill, most-restrictive-wins, **check-and-deduct atomic via a Redis Lua script**, mirrored to `credit_buckets` on settle so a Redis flush degrades to a Postgres re-read rather than granting unlimited usage.
- **The credit and the price catalog** (§18.3): 1 credit = $0.001 of cost; every action charged the exact catalogued cost of its calls and vendor units, auxiliary calls included; `eulen/accounts/pricing/catalog.toml` append-only, effective-dated and version-locked. **Superseded 2026-09-27** the action weights and the additive `w_aux` this phase originally built.
- **Hold-then-charge** (§18.5, §18.6): a refunded hold before any expensive work — the 97th percentile of a calibrated turn (the 95th until 2026-11-10, §32.109), or every call's hard bound — then an exact charge written line by line to `ledger_lines`; an overrun is debited, bounded by three concurrent actions, and a stranded hold is swept. *(Until 2026-09-27: an overrun was absorbed, never charged back.)*
- **Overage** as a third, non-time-based ledger, drawn only after both windows are exhausted; 1.4× markup; offered **only at the moment of block** (§18.7).
- **Disclosure before the block** (§18.8): remaining budget queryable at any time and returned on every generation response; a hard block is a distinct, honest response carrying the binding window, the exact reset instant, and overage availability.
- **The cost ledger** (§25.2): every model call recorded with `purpose`, input/cached-input/output tokens and real dollar cost, to Postgres and Tinybird, reconciled nightly. The **founder attribution rule** of §18.9 is implemented here: work serving a user's request — **memory included** — is attributed to that user's buckets and never classified as platform cost.
- **Institutional licensing** (§19.6): `institutions` / `institution_seats`; **hashed, single-use activation keys with an atomic redeem and per-IP rate limiting**; seats as annual Plus, Pro or Max at one tier per institution; the volume-discount schedule; **no self-serve institutional checkout endpoint exists**; a personal payment method addable on an institutional seat.
- **Downgrade and payment failure** (§19.5): `status = 'paused'` plus an `entitlement_snapshots` row. **Dormancy is computed at use time, never materialised by a destructive write** (§32.58).
- **The capabilities endpoint** (§26.2) — entitlements, caps and limits, so no client hardcodes a tier rule.

**Provisioning.** Stripe account, products and prices (Plus/Pro/Max × monthly/annual, plus overage); Tinybird.

**Verification.**
- **Token-bucket concurrency test**: concurrent requests cannot overdraw a bucket (§29.2).
- **Reservation-release test**: a failed or cancelled operation never leaves a student charged.
- Most-restrictive-wins asserted across both windows and both pools.
- Stripe idempotency: the same event delivered twice produces one effect; an unknown event type returns 200.
- Activation-key redeem is atomic under concurrency and single-use.
- Downgrade → re-upgrade restores entitlements exactly, with nothing deleted in between.
- Ledger rows reconcile against Tinybird nightly in a test harness.

**Explicitly not in this phase.** Any actual model call. The ledger and buckets are exercised against synthetic actions until Phase 5.

---

## Phase 5 — Inference layer, admission control & saturation

**Establishes.** The first real model call — metered, queued, purpose-tagged, and wire-correct.

**Depends on.** Phase 4 (metering must precede inference — §0.3).

**Scope.**
- The **DeepSeek client**: a thin Eulen-owned serialization layer over the `openai` SDK pointed at DeepSeek's own API (`deepseek-flash`; every other model through the OpenRouter model gateway, §32.103), with the **model identifier and endpoint as configuration, never hardcoded** (§9.1, §9.2, §32.9). Until 2026-11-07 it pointed at DeepInfra, the provider §32.103 retired.
- **The wire contract, implemented on day one and unit-tested** (§9.3): assistant `content` is `""` and **never `null`** (schema-enforced `not null`); `reasoning_content` round-trips on every reasoning-carrying turn; tool results are `role: 'tool'` messages; `stream_options.include_usage` always on with `usage` preceding `finish`; per-request `purpose` tagging with a distinguishing transport header; credentials resolved per request from a reference and format-checked, with errors naming the entry point and never the key; capability checks before any credential, attachment or network I/O; a byte budget on accumulated attachment payload with oldest-first placeholder replacement rather than hard failure.
- **Reasoning temperature** (§9.5): the served model's own levels (`INFERENCE_REASONING_LEVELS`; today `none`/`low`/`high`/`max`, default `high`) persisted as a per-user default, **each sent on the wire under its own name — no aliasing, no step-up mapping** — with `low` as the internal level for Eulen's own calls; the Idle tier gate showing the most intensive level as visible-but-locked with server-side refusal. The Low/Medium/High ladder this phase first built, mapped one step above each rung's namesake with `none` never sent (§32.34), was superseded on 2026-11-07 (§32.103). **The decoupling is structural: the tool-selection function does not receive the reasoning parameter at all** (§32.33).
- **Structured output** (§9.6): `instructor` + `json-repair` into Pydantic models. **The documented `json_schema`-rejection failure mode is deliberately reproduced against the real served route before the stack is relied on** (DeepSeek's since 2026-11-07, §32.103; DeepInfra's when this phase shipped) — not assumed handled (§32.10).
- **Admission control and saturation** (§20): a bounded concurrency semaphore sized to confirmed provider capacity, fronted by a three-class priority queue (Max, then Plus and Pro, then Idle) **with wait-time aging so the Standard class can never be starved** (§32.59). Priority affects queue position only — never capability, never reasoning quality, never tool availability.
- **The queued state** (§20.3): a genuine `queued` event, distinct from latency and from a usage block. **No ETA is computed and no queue position is exposed** — not as a UI choice, but so no future client can render one.
- **Provider failure** (§20.5): honest retryable failure, **reservation released**, circuit breaker shifting the admission layer into a queued posture rather than failing every request.
- The `purpose` enum, and the **append-never-prepend** rule for auxiliary calls (§9.4, §32.32).

**Provisioning.** A DeepSeek account and API key for the chat model, and an OpenRouter key for the model gateway (§32.103). Until 2026-11-07: a DeepInfra account and API key.

**Verification.**
- Wire-contract tests for every rule in §9.3 — the `null`-content case specifically, since it silently bricks a session downstream.
- **Reasoning/tool decoupling test**: the tool set offered is identical across every reasoning level the served model offers, with all else fixed (§29.2).
- The `json_schema` rejection is reproduced and the fallback verified against the live endpoint, and the route's real effort vocabulary is asserted there too — §9.5's levels are only correct if every one is a value the served model accepts.
- Every model call appears in the ledger with a correct `purpose` and settles against real `usage`.
- Priority ordering holds under load, **and aging prevents Standard-class starvation** — asserted, not assumed.
- A queued turn emits the queued event and carries no numeric estimate anywhere in the payload.

---

## Phase 6 — Conversation, context assembly, memory & streaming

**Establishes.** A complete chat turn end to end — persisted, assembled, streamed, remembered. Ungrounded, because retrieval arrives in Phase 7.

**Depends on.** Phase 5 (inference).

**Scope.**
- **Conversation model** (§7.1–§7.4): `threads`, `messages` as an append-only **DAG** with `parent_message_id`, `generations`. Edit-forks, resend (regenerate in place on the latest, fork on any earlier), alternative responses as **the same request generated again, with no user-facing setting**, soft delete excluded from both the UI **and context assembly**.
- **Durability ordering** (§7.2): the user message persisted, and the `generations` row created, **before** any expensive work.
- **Streaming and reattachment** (§7.5, §32.27): SSE, with every chunk mirrored to a Redis Stream keyed by `generation_id` and resumable via `Last-Event-ID`; assembled content written to `messages` on completion. A single authenticated `GET /v1/events` stream for asynchronous notifications. **SSE only — no WebSocket layer.**
- **Context assembly** (§8): the **three structural regions** — A (stable prefix, never evictable), B (dynamic context snapshot, materialised as a user-role message **after** region A), C (message surface, evictable with a verbatim-retained tail). Priority-ordered truncation; the **256K ceiling** with the assembler targeting a practical budget beneath it — the 256K input point was measured and is served (§33.1 item 3, 2026-09-30), so this is no longer pending a load test.
- **The safety-preservation property test** (§8.4, §29.2): no input — however long a history, however many passages — can produce an assembled context missing region-A content. If region A plus the current turn will not fit, the request fails explicitly rather than silently shipping a truncated safety layer.
- **The user-specific prompt** (§8.3): deterministically assembled from profile plus ranked memory, **never a model call** (§32.30).
- **Compaction** (§8.6): auxiliary, appending, `purpose`-tagged, charged exactly to the triggering turn, and **merge-never-copy-forward** so summaries of summaries cannot degrade an indefinitely retained thread (§32.31).
- **The memory layer** (§11), built here because it is one of region B's contents: `user_memories` exactly as `EULEN_MEMORY_ARCHITECTURE.md` §2.1 specifies; the **LLM-mediated ADD/UPDATE/DELETE/NOOP lifecycle run asynchronously off the response path**, idempotent per `source_turn_id`; **panel CRUD where a user delete is a real `DELETE`** and a system supersession sets `status='superseded'`; bounded top-k hybrid retrieval, **never bulk injection**; **precedence enforced deterministically at the point memory is applied** via the `category` field; graceful read degradation — a memory-store timeout degrades the turn to "answer without memory," never fails it. **Each fact records the university and major it depends on, and applies only while the student's profile still names them** (§11.7): the judge classifies the dependency, the application decides at read time, the panel lists every stored fact with `applies_now` and lets the student re-tie it, and a profile change writes nothing to memory. **The per-user ceiling is enforced at the one write, under the student's lock** (§11.5, §32.77): a student's own entry is refused at it (`409 memory_full`), Eulen's inference makes room only from facts it wrote and the student never touched (and learns nothing otherwise), and a fact's text is bounded whoever wrote it.
- **The memory write path as a security boundary** (§11.8): externally fetched content is **never** a memory-extraction candidate; only the student's own authored turns are.
- Title generation, `purpose`-tagged and charged exactly to the turn's retention.

**Provisioning.** None new.

**Verification.**
- **Fork semantics**: a fork inherits no scheduled work and shares rather than copies attachment objects (§29.2) — the scheduled-work half is asserted again in Phase 10 when tasks exist.
- **Retention semantics**: message soft-delete, memory hard-delete and account soft-delete each behave exactly as §4.6 specifies (§29.2).
- The safety-preservation property test passes under adversarial inputs.
- Reattachment: a dropped SSE connection resumes without duplicate or lost chunks.
- Deleted messages do not appear in assembled context.
- Compaction merges rather than copies forward, asserted over repeated compactions.
- Memory precedence: a `safety_sensitive` row cannot override a guardrail.
- **Memory follows the profile** (§11.7): a fact tied to a university or major is not shown to a turn once the profile names another, is still listed in the panel, and applies again on return; a profile change writes nothing to `user_memories`; the judge sees only the facts that apply now; a turn written before a change of context is declined (`tests/eulen/memory/test_context.py`, `test_memory.py`, `tests/eulen/chat/test_jobs.py`, `test_routes.py`).
- **The ceiling cannot be bypassed** (§32.77): concurrent student entries and racing panel and judge writes never overshoot it and never lose an accepted student entry; a student's entry at the ceiling is refused with nothing given up; only an untouched inference is ever superseded to make room; nothing but `service.add` constructs a memory row (`tests/eulen/memory/test_ceiling.py`).

---

## Phase 7 — Retrieval, grounding & the citation guarantee

**Establishes.** Grounded answers whose citations are verified in code rather than promised in a prompt.

**Depends on.** Phase 6 (a turn to ground).

**Scope.**
- **The chunk and grounding schema** (§10.4, §32.38): `corpus_documents`, `corpus_chunks` with **`(document_id, page, bbox)` mandatory on every chunk**, `corpus_chunk_embeddings` in a separate table so re-embedding never rewrites chunk rows.
- **The routing layer** (§10.2): one structured-output call per turn at `purpose = router`, on the internal reasoning rung (§9.5), returning grounding need, source selection, scope hint, `is_course_specific`, the **deep-research escalation score as a second threshold on the same classification**, detected language and dialect. Briefly cached per (thread, normalised turn) so a resend does not re-pay.
- **Silo selection and fallback** (§10.5): university+major → major → global, implemented as **one index with metadata predicates and a scope-derived boost, not three physical indexes** (§32.39).
- **The source-priority hierarchy** (§10.1.1, §32.71): sources registered with a priority and a health state; **book library highest**; descent on absence; **the hierarchy is configuration, not control flow**; descent bounded by the turn's budget and a per-turn rung ceiling; consulted and skipped rungs recorded in `retrieval_events`.
- **Capability states** (§10.11, §32.44): `ok` / `empty` / `absent` / `error` / `not_checked` returned by every source, recorded per turn, and **`error` never presented as `empty`**. These are fallback triggers, not terminal conditions.
- **Ranking pipeline**: hybrid pgvector ANN + Postgres full-text/BM25 candidate generation → silo boost → credibility adjustment → **cross-encoder rerank via the hosted GPU route** (in-process `rerankers` retained as the fallback) → top-k. Arabic-aware text-search configuration on the lexical arm (§10.5).
- **Citation enforcement** (§10.12, §32.38): every quoted span verified as a **literal substring** of its cited chunk with the cited page inside that chunk's span; a violation strips the citation and regenerates once with a corrective trailing instruction; a second violation degrades to an explicitly uncited answer. `message_citations.verified` records the outcome; the failure rate is a monitored metric.
- **Explicit per-turn scope control** (§10.6): `scope: {kind, ids}` accepting **visible object identifiers only — never a retrieval tier**; absent means automatic.
- **The retrieval evaluation harness** (§10.13, §32.45), built here because everything above is otherwise unfalsifiable: **Tier 1 deterministic, zero-inference, gating every merge** — `recall@k`, `nDCG@k`, silo-fallback correctness, citation-verifiability rate, capability-state correctness, **all reported per language**. Tier 2 (`ragas` LLM-judge) runs nightly and per release candidate, gating releases only. The versioned gold set of ~200–300 pairs, **half English and half Arabic**, begins here.

**Provisioning.** Embedding model access (dimension ≤ 2000 per §32.14).

**Verification.**
- **Citation enforcement test**: a fabricated quote is caught and never reaches a student (§29.2).
- Tier 1 harness green and wired as a merge gate, reporting both languages separately.
- Hierarchy descent: a forced `absent` on the top rung falls through and records why; a forced `error` is not reported as `empty`.
- Scope control accepts only visible identifiers; a retrieval-tier value is rejected.
- Bbox round-trip survives the coordinate transform, including a rotated page and a `CropBox`-offset page.

**Explicitly not in this phase.** External sources (Phase 8) and real corpus content (Phase 9). The hierarchy is exercised against fixtures.

---

## Phase 8 — External sources & the retrieval-side security boundary

**Establishes.** Every rung beneath the book library, and the single choke point through which all externally fetched content passes.

**Depends on.** Phase 7 (the hierarchy and capability states these plug into).

**Scope.**
- **The retrieval-side security choke point** (§21.4, §32.60), built **before** the sources that need it: SSRF guard with **resolve-then-validate-then-pin** against DNS rebinding; three-tier anti-bot/block detection so a Cloudflare interstitial is never summarised or cited as a source; hidden-content sanitisation stripping CSS-hidden elements, `aria-hidden`, `<template>`, zero-width Unicode and control characters; **`trafilatura`** boilerplate extraction. Pipeline order is fixed: `fetch → anti-bot gate → sanitize → trafilatura → chunk`.
- **Credential scrubbing on every tool exception** before its text can reach the model or a log — load-bearing because conversations are retained indefinitely (§21.1).
- **Fetch posture** (§32.61): **`robots.txt` is not consulted.** Honest identification via a stable `User-Agent` with a contact URL, per-host rate limiting with adaptive throttling, `429`/`Retry-After` obeyed, and **authentication and paywall boundaries never bypassed**.
- **Fetch escalation ladder** (§10.9, §32.43): `curl-cffi` → Firecrawl hosted → headless browser. No LLM-driven browsing.
- **Academic sources** (§10.7): PubMed/PMC OA, arXiv, Crossref, DOAJ, Springer free tier, OpenAlex. **JSTOR excluded outright.** Semantic Scholar treated as unavailable-until-confirmed with no hard dependency.
- **Arabic sources** (§10.7.1): DOAJ `bibjson.language:ar` and OpenAlex `filter=language:ar`, with **local language resolution** against each candidate's own title and abstract — because both upstream flags are demonstrably noisy. A mislabelled work is relabelled and kept, never dropped (amended 2026-09-30, C4; §10.7.3).
- **OpenAlex metering** (§10.7.2): keyed access, $1/day free, $1 per 1,000 searches. Usage recorded so §33.1 item 9 can be settled on measured volume.
- **Credibility** (§10.7, §32.40): DOAJ membership as a positive signal; **Crossref/Retraction Watch retraction exclusion — excluded from grounding entirely, not down-ranked** — refreshed on a schedule so a newly retracted source stops being cited; citation-count and recency re-ranking.
- ~~**Elicit**~~ — **removed, founder decision 2026-09-18** (§10.8). The rung is not built. The ruling it leaves behind still binds every source: **a vendor's synthesis endpoint is never called**, which now also excludes Exa's `/answer` and Exa Agent (§33.1 item 6). Copy and prompts frame grounded answers as **well-evidenced, never exhaustive**.
- **Firecrawl** (§10.9): hosted API only, **never self-hosted** (AGPL, §32.42). `/scrape`, `/search`, `/map`, `/parse`, plus `read_paper`/`search_papers`.
- **Web search** (§10.9, §32.11): **Brave primary, Tavily secondary** (the bilingual evaluation ran 2026-09-17, §33.1 item 7), behind one `WebSearch` protocol. Drawing the **separate web-search quota** (§18.2).
- **The shared scraped-content cache** (§10.10): keyed by URL hash, **content-scoped and never user-scoped**, with freshness via Firecrawl `changeTracking` rather than a hand-rolled differ.

**Provisioning.** Firecrawl plan; Brave key (primary, §33.1 item 7) and Tavily key (secondary); **OpenAlex API key — and it is no longer optional**: §33.1 item 6 measured the keyless polite pool refusing with `429 Insufficient budget` after well under a hundred searches from one address, so an unkeyed deployment has no OpenAlex at all rather than a slower one; Crossref polite-pool contact; Springer key. **No Elicit seat — removed 2026-09-18.**

**Verification.**
- SSRF guard rejects userinfo, blocklisted suffixes, legacy IPv4 spellings, **and a DNS-rebinding case** — the one the reference implementation misses.
- An anti-bot interstitial is detected and never enters context.
- A tool exception containing a credential is scrubbed before logging and before reaching the model.
- Retraction exclusion: a retracted DOI cannot ground an answer.
- Language resolution relabels known false positives from both upstream sources and drops nothing for its language (C4, §10.7.3).
- **Provider-unavailable test**: with any one academic provider forced unavailable, retrieval completes normally down the hierarchy and the response does not misrepresent what answered. (Written against Elicit originally; Elicit is removed, the test is not — §10.1.1's guarantee is about *any* source, and the Elicit removal is the first real exercise of it.)

---

## Phase 9 — Ingestion: attachments, and consuming the book library

**Establishes.** Documents becoming retrievable chunks — both the interactive path and the batch path.

**Depends on.** Phase 7 (chunk schema), Phase 8 (Grobid sits alongside the source stack).
**Consumes.** The book-library scanning operation, as an external dependency (§0.5).

**Scope.**
- **The accepted-type registry** (§7.6) as a single declarative module: MIME type, magic-byte signature, ingestion route, size cap, mitigations. The **day-one list**: PDF (born-digital and scanned), DOCX, PPTX, XLSX/CSV, common image formats, **handwritten-note images**, audio, plain text/Markdown, `.bib`/`.ris`, code files. **Video is excluded**, so the 200 MB cap applies to audio only.
- **Declared MIME type is never trusted** — magic-byte sniffing and re-validation before any parser touches bytes. `GET /v1/capabilities/attachments` serves the registry so **no unprocessable type is ever offered** and there is no rejection state to design.
- **Per-file caps only.** No per-conversation aggregate and no tier multiplier: credit metering already bounds volume more tightly (§7.6).
- **Upload hardening**: `pypdf` structural sanitisation stripping `/OpenAction`, `/AA`, embedded files and JavaScript; `.ipynb` parsed as JSON **with outputs stripped**, not read as raw text; code files read as text and **never executed, interpreted, or written to a path**.
- **Two separate pipelines sharing one chunk schema** (§7.7, §32.28): the interactive attachment path (seconds, always-on) and the batch book-library path (minutes, run-and-release `ingest` image). Not one capability.
- **The born-digital vs. scanned branch before any OCR spend** (§10.3.2, §32.37).
- **Three quality gates** (§10.3.3, §32.37), all writing `quality_flags` under a **flag-rather-than-delete** discipline: per-page extraction confidence **publishing its own precision/recall** because that ratio *is* the ingestion cost model; **repetition/degeneracy detection** on OCR output, since a silently duplicated paragraph poisons the index without throwing; script/language mismatch detection.
- **The engine-agnostic `DocumentParser` protocol** so the bake-off's outcome changes configuration and a dependency, not the pipeline. **Docling is the structural parser; Azure AI Document Intelligence is the OCR engine the bake-off selected** (§32.12, §10.3.4).
- **The Arabic OCR/parsing acceptance gate** (§33.1 item 1) ran here: KITAB-Bench + Misraj-DocOCR + 20–30 real scanned Jordanian pages including phone captures + ~10 digital Arabic PDFs, with `pdfplumber` as the measurement harness, **scored through Phase 7's Tier 1 harness rather than on a vendor benchmark**. **Covered handwriting**, since the day-one list accepts handwritten notes; the result is recorded in `eval/ocr/README.md`.
- **Grobid** as a small separate JVM service, scoped to the academic-reference lane only (§16.4, §32.13).
- **The `licence_cleared_at` gate** (§10.3.1): null until clearance is recorded, and **the retrieval query filters on it unconditionally** — an uncleared document can be indexed for evaluation but never returned to a student.
- **Consuming the external deliverable**: the batch pipeline ingests whatever the scanning operation has produced, incrementally and re-runnably. **The phase completes with an empty corpus**; §10.1.1's hierarchy makes that ordinary.

**Provisioning.** Grobid hosting; OCR/VLM engine access per the bake-off outcome; batch compute for the `ingest` image.

**Verification.**
- **Licence-gate test**: an uncleared document can never be returned to a student (§29.2).
- Magic-byte mismatch is rejected before parsing; a sanitised PDF has its active content stripped.
- Born-digital documents consume no OCR budget — asserted by instrumentation, not inspection.
- Repetition-collapse and low-confidence pages are flagged, not dropped.
- The bake-off produces a published, reproducible score per engine **per language, including handwriting**, and the winner is recorded with its numbers.
- **The whole phase passes with an empty book library**, proving the external dependency is genuinely non-blocking.

---

## Phase 10 — Agentic capability: Deep Research, Council, agent tasks & skills

**Establishes.** The Max-tier layer. In scope for launch under §0.2.

**Depends on.** Phase 8 (sources for Deep Research), Phase 9 (corpus), Phase 2 (scheduler).

**Scope.**
- **Deep Research** (§12): `deep_research_runs` as a durable, resumable, cancellable job streaming progress into the thread's SSE channel. **Both entry points hit one endpoint requiring explicit `confirmed: true` — a server-enforced precondition, so a client bug cannot spend quota silently.** The **statistical stop condition** (`0.4·coverage + 0.3·consistency + 0.3·saturation`, threshold 0.7) ported as a small strategy rather than a vendored module, **calibrated per language** because the coverage term is lexical and weak under Arabic morphology. **Hard batch and credit ceilings** bound every run. Tier gate: Idle none (visible-but-locked), Mach limited, Escape full.
- **Council** (§13): `council_sessions` / `council_takes`; independent takes → cross-review of others' answers → first-person synthesis. **Panelists differ by trailing role message, never by system prompt** (§32.32) — the single largest cost lever on the surface. Its **own reasoning dial**, independent of Chat's. Max-exclusive, drawing the general pool.
- **Agent tasks and the scheduler** (§14): all three shapes — recurring monitoring, deadline/exam prep, parallel multi-part research. `scheduled_tasks` / `task_runs` with the five semantics: **minimum 5-minute recurring interval; RFC-3339 UTC with an explicit required timezone never inferred; DST gaps rejected and overlaps resolved to the earlier instant; forks inherit nothing; runs idempotent per `(task_id, scheduled_instant)`.**
- **Recurring monitoring's honest failure state** (§14.3, §32.48): Firecrawl `changeTracking` as the primary signal; adaptive relocation **scoped narrowly to monitoring only**; a task that cannot locate its target records the reason and surfaces a degraded state — **never "nothing new"** — self-pausing after N consecutive failures.
- **Tool-loop guards** (§14.4, §32.49): repeat-tool-reminder chained on canonicalized tool+arguments where bookkeeping calls do not launder a loop; cooperative per-tool timeouts; **hidden, non-model-facing budgets** on search result count, query count and output characters, with round-robin merging rather than concatenate-and-truncate.
- **Skills** (§15): three provenance tiers; **two-stage progressive disclosure** — a stable catalog in region A, bodies loaded only on invocation (§32.51); **structurally capped privilege** — skill content enters region B as ordinary user-role content and the tool-selection function receives no skill-derived input (§32.50); the **community library** with a lightweight publication review, an internal-only review endpoint (§32.52), and adoption copying the body so a later author edit does not silently change adopters' behaviour.
- **Study groups** (§16.5, §16.5.1): Max creates; **Plus, Pro and Max join by single-use expiring invite, Idle excluded**; invite-only with no discovery; owner/contributor/reader; **each participant's turns draw their own windows and entitlements — no pooling, ratified by A4 on 2026-09-29**; at most 10 owned groups per account and 50 seats per group; the owner lists and revokes open invites; deleting an account leaves its groups; report-and-remove moderation; shared threads read by every member and posted in by contributors and the owner, with per-message authorship and no private context in a shared answer.
- **Dormancy** (§19.5, §32.58): tasks, skills and Council/study-group access go dormant on downgrade, computed at use time, restored exactly on re-upgrade.

**Provisioning.** None new beyond Phase 8.

**Verification.**
- **Scheduler semantics tests**: minimum interval, DST gap rejection, overlap resolution, per-instant idempotency (§29.2).
- **Fork inherits no scheduled task** (§29.2) — now assertable, since tasks exist.
- Deep Research without `confirmed: true` is refused server-side.
- The stop condition terminates on a saturating corpus and respects both ceilings; calibrated separately per language.
- **Skill privilege test**: the tool set offered is identical with and without an active skill (§29.2).
- A monitoring task whose target vanishes reports a degraded state, never "nothing new."
- Downgrade → re-upgrade restores a scheduled task at its exact `next_run_at`.
- **Shared threads** (§16.5.1): a member's turn in another's thread is authored by and metered against the member alone; a reader is refused as `read_only` and a suspended member as `not_entitled`, restored on re-upgrade; no memory or automatic personal-material passage reaches a shared answer; two simultaneous sends extend the thread rather than fork it; removing a member unshares their threads and resolves reports against them (`tests/eulen/agent/test_shared_threads.py`, `test_study_groups.py`).
- **Queue, Steer and Stop** (§7.9): a message sent during an answer waits invisibly and runs in order; a steer interrupts, keeps the partial answer and runs ahead of the queue; Stop keeps what was produced and charges only the work performed, releasing a turn stopped before any work whole; a withdrawn or refused submission is never charged; a turn no worker picked up is closed free by the sweeper and the queue moves on (`tests/eulen/chat/test_turn_queue.py`, `test_route_edges.py`).
- **Shared-thread awareness and departures** (§16.5.1): the model is told the group, its people and roles, who started the thread and who is asking, with every student message attributed and the asker's profile marked private; reasoning is its author's alone; stopping or steering another member's turn needs the owner's setting, which binds the owner; a departing participant keeps an exact snapshot, their running answer and their Deep Research report complete into it, and what they had queued is withdrawn (`tests/eulen/agent/test_shared_threads.py`, `test_study_groups.py`).

---

## Phase 11 — Workspace: Library, Writer, artifacts & export

**Establishes.** What a student produces and takes away.

**Depends on.** Phase 7 (citation plumbing shared with Writer), Phase 9 (ingestion for uploads and imports).

**Scope.**
- **Library** (§16.1): personal uploads, saved sources and passages; **flat, searchable, taggable — search-first, not a folder tree**. Library items are `corpus_documents`, so an item is directly scopable in a turn with no separate retrieval path. **The built-in corpus is never browsable** — no endpoint returns corpus-wide listings, counts or coverage.
- **Reference-manager import** (§16.1, §32.53), every tier: **Zotero and Mendeley via OAuth Web APIs; EndNote via file import** (`.ris`/`.bib`/`.xml`), because EndNote exposes no comparable public sync API. Async job creating `library_items` and `source_records`, deduplicated by DOI then normalised title+year.
- **Writer** (§16.2): one shell, three sub-editors — document canvas, spreadsheet grid, slide editor. **Tier gate: Idle gets the document canvas only; Plus, Pro and Max unlock all three.** `documents` with **structured JSON content, never HTML or a rendered blob**, plus append-only `document_revisions` where **every assistant-authored change is attributable and reversible** — Eulen drafts *with* the student, never a silent full replacement (§32.54).
- **Inline citations in documents** use the same grounding mechanism and the same verification as Chat (§10.12).
- **Flashcards and quizzes** (§16.3): `card_sets` / `cards` with a typed shape per kind, produced by skills or agent tasks, served to a **dedicated review surface** rather than rendered as chat text. CSV export of question/answer pairs. **No spaced-repetition scheduling** — none is specified upstream and none is invented.
- **Export** (§16.4, §32.18), **full parity on every tier**: `python-docx`, `openpyxl`, `python-pptx`, and **WeasyPrint** for PDF via an HTML/CSS intermediate — chosen because Pango/HarfBuzz shaping is what makes correct Arabic glyph shaping and bidi reordering achievable at all. Exports render asynchronously into `exp/`, delivered by presigned URL, deleted after 7 days and regenerable.
- **Diagrams as code** (§16.4.1, §32.70): the model emits a **schema-validated** text specification the client renders; server-side render to SVG/PNG for export embedding. **Audio summaries are out of MVP scope**, named explicitly.
- **Bibliography extraction** via Grobid into BibTeX/RIS (§16.4).

**Provisioning.** Zotero and Mendeley OAuth application registrations.

**Verification.**
- **Arabic export tests** (§29.2): correct shaping and direction in DOCX, XLSX, PPTX **and** PDF — the Office writers emit markup and require explicit bidi properties, so this does not happen by default.
- Assistant edits in a document are attributable and individually reversible.
- A malformed diagram specification fails validation server-side and never reaches a client.
- Reference-manager import deduplicates correctly across all three vendors.
- Corpus non-enumerability: no endpoint exposes built-in corpus listings or counts.
- Export parity asserted across all three tiers.

---

## Phase 12 — Retention surfaces, analytics & launch readiness

**Establishes.** The remaining user-facing surfaces, the Track A feed, and the gates that permit go-live.

**Depends on.** Phases 1–11.

**Scope — retention surfaces.**
- **Dashboard** (§17.1): the widget set by tier. **No dashboard payload at all is returned for Idle** — not an empty one, because an empty dashboard would violate the never-fabricate line. Widgets read pre-materialised rollups with a **documented staleness bound (≤5 minutes)**, except the usage widget, which reads **live** bucket state (§32.23).
- **Streak** (§17.2): consecutive days with a substantive interaction — a message sent and answered, **not app opens**. Computed in the **student's local day**, since a UTC boundary would fabricate a broken streak for a 1am session. **No streak-break notification exists** — enforced by the category enum not containing one.
- **Weekly recap** (§17.3): fixed weekly cadence summarising the seven days prior. Everything in it actually happened. **If a week has nothing worth reporting, no recap generates and no notification fires** — there is no hollow "quiet week" path in the code. The full recap is always available first, complete, **never gated behind a share**. Its model call has no triggering turn and is therefore platform cost (§18.9 Group A).
- **Notifications** (§17.4, §32.56): the **closed** category enum; in-app via SSE plus email; durable `notifications` rows so an offline student sees them on return; transport-agnostic so native push later adds a deliverer, not a schema.

**Scope — analytics and the Track A feed.**
- **Tinybird** streams (§4.5): cost ledger, memory event log, retrieval telemetry, usage rollups.
- **The `activity` cost dimension** (§32.72, §18.9 Group D). **[DECIDED — founder, 2026-08-27: the cost of every Group D activity is tracked separately.]** Assigned here because Phase 12 owns the ledger surface and is the first phase from which all eight activities are visible at once; Phase 7 recorded the decision and deliberately did not implement it, because a dimension added by the phase that needs one member is a dimension shaped by one member.
  - **Scope.** A closed `activity` enum in full — Group D's values plus `product` (eight at the outset; `reasoning_effort_evaluation` added 2026-09-25 by founder decision, for `eval/thinking/`'s judge panel) — declared once, for the reason §9.4 declares `purpose` once: a value added later leaves every earlier row unclassifiable. `activity` on every cost-ledger row. Two recording paths: the in-application path for activities that drive the configured provider (Tier 2), and a **development-spend recorder** for the offline scripts that never open a request (`ocr_bakeoff`, `load_test`, `prefix_cache_measurement`, `dspy_compilation`, and the two Phase 8 comparisons). A per-activity rollup so §18.9's register reads as a number.
  - **Acceptance criteria.** Every cost-ledger row carries both `purpose` and `activity`. A request-path call carries `activity = product` and **no student turn can carry any other value**. Each of the eight Group D activities is summable on its own and against the others. Product cost and development cost are one `GROUP BY` apart on one stream, not two systems. §18.9's register is reproducible from the ledger without a spreadsheet.
  - **Migration requirements.** **None expected, and that is a property of the design rather than an assumption** (§32.72): Group D spend has no student, no metered action and no bucket, so it never reaches `credit_ledger`, and `activity` lives only on the Tinybird stream. `generations.purpose` and the `model_purpose` Postgres enum are **not** touched. Should a durable Postgres record of development spend later be wanted, that is a new table rather than a column on an existing one — a Group D activity creates no `generations` row to hang one from.
  - **Ledger integration.** The in-application path extends §25.2's existing platform-call recording, which already carries a `purpose` and no student. The offline recorder writes the same row shape to the same datasource, so a reader cannot tell which path produced a row and no aggregate has to union two sources. **Tier 2's usage must be measured rather than estimated**: its calls are made by `ragas` rather than by Eulen's metered path, so the provider client it is handed is wrapped to accumulate the returned `usage` blocks.
  - **Tests.** The enum is closed and covers Group D exactly — asserted against §18.9's register rather than against a copy of it. A request-path call cannot be recorded with a non-`product` activity. Each activity is independently summable over a seeded stream. The offline recorder and the in-application path produce byte-identical row shapes. Tier 2's recorded token counts equal the provider's own reported usage for the same run, so the figure is a measurement and not an estimate. An unconfigured Tinybird skips the sink without failing the activity, exactly as it does for product spend.
- **The Track A outbox** (§23.3, §32.63): `outbound_events` written **in the same transaction as the state change that caused it**; `event_id` globally unique and **reused verbatim on retry**; exponential backoff; a `400` is terminal and alerts, because the contract states retrying it fails identically.
- **The v1 contract implemented exactly as published** (§23.2): envelope, `X-Aimware-Signature` with HMAC-SHA256 over `f"{t}."` + **raw body bytes** (never a re-serialization), 300-second tolerance, and the six-type vocabulary. **Revenue is never emitted** — Stripe is Track A's own feed and the sole source of truth for money.
- **The reconciliation counterpart** (§23.4, §32.64): `GET /internal/v1/events?since&until&cursor`, signed with the same shared secret, returning **outbox envelopes verbatim** — a reshaped summary cannot be reconciled against.
- **Platform-side full-account export** (§25.4, §32.69): internal-only, service-authenticated, **audit row written before the export runs**, 7-day artifact retention, credentials excluded, soft-deleted accounts included **and flagged**.

**Scope — launch readiness.**
- **The 256K load test** (§33.1 item 3) — **run 2026-09-30** (`eval/launch/load_test_256k/`): the 262,144-token input point is served (200/200 requests, 0 failures, TTFT p50 ≈12 s). The §20.2 semaphore is a separate question, settled by decision rather than by this run — it was DeepInfra's documented per-model concurrency limit (200), and since 2026-11-07 it is 400 (`INFERENCE_MAX_CONCURRENCY`), beneath DeepSeek's documented 2,500 per account (§32.103).
- **The prefix-cache measurement** (§33.1 item 4) — **settled 2026-09-10**: DeepInfra prices cached input at $0.015/M against $0.06/M, and Council's trailing-role layout caches 62.4% of its input, cutting a fan-out's input cost 46.8% (`eval/launch/prefix_cache.json`); §32.32's layout discipline is banked rather than pending.
- **Hold calibration** per served model (`tools.economics_calibration derive`, checked by `--check`), and the three reconciliations of §25.2 — ledger against stream nightly, ledger against invoice monthly. *(Replaced 2026-09-27 the `w_aux` calibration, §33.1 item 2.)*
- **Monitored metrics live** (§25.3): citation verification failure rate, hold overrun rate, absorbed cost by cause, ledger reconciliation, cached-vs-uncached ratio, capability-state distribution, queue depth and wait by class, ingestion routing precision/recall, per-language retrieval scores.
- **Security review** across §21 in full; **operational runbook**; secret-rotation procedure.
- **Tier 2 evaluation green**, with the **Arabic judge configuration validated against human-scored samples and its agreement rate published** before any Arabic number is treated as evidence. (The founder waived the human-scored part on 2026-10-23: a blind AI evaluator under the pre-registered audit is accepted, §32.45.)

**Provisioning.** Track A shared secret, exchanged out of band; production Stripe keys; production DeepSeek capacity confirmation (DeepInfra's until 2026-11-07, §32.103).

**Verification.**
- **Outbox tests** (§29.2): `event_id` reuse on retry; the event written in its causing transaction; the signature computed over raw bytes.
- The Track A feed verified against a **signed-payload harness and a contract test double** — this remains the one integration with no live counterparty until Track A is deployed with a shared secret (§29.3).
- Idle receives no dashboard payload; the usage widget is never stale.
- A week with nothing to report generates no recap and no notification.
- The full non-optional test list of §29.2 passes in aggregate.
- Load test complete, and the §20.2 semaphore set to the provider's documented per-model concurrency limit (200) rather than a conservative guess.
- **§18.9's register reproduced from the ledger**: every Group D activity summable on its own, product and development cost summable together, and Tier 2's recorded usage equal to the provider's own for the same run.

---

## 13. Architecture coverage map

Every section of `EULEN_BACKEND_ARCHITECTURE.md` maps to at least one phase. This table exists so a reader can confirm nothing was dropped in sequencing.

| Architecture § | Subject | Phase |
|---|---|---|
| §1, §2 | Scope, overview, request path | 1 (skeleton), realised across 4–7 |
| §3 | Technology stack | 1, 2 |
| §4.1–§4.2 | Database, schema domains | 2, then each owning phase |
| §4.3 | Object storage | 2 |
| §4.4 | Redis roles | 2 |
| §4.5 | Tinybird | 12 |
| §4.6 | Retention and deletion semantics | 3 (account), 6 (message, memory) |
| §5 | Identity, accounts, onboarding | 3 |
| §6 | Abuse prevention | 3 |
| §7 | Conversation system | 6 (model, streaming), 9 (attachments) |
| §8 | Context assembly, 256K budget | 6, budget confirmed 12 |
| §9 | Inference layer | 5 |
| §10.1–§10.6 | Grounding, hierarchy, routing, silos, scope | 7 |
| §10.7–§10.10 | External sources, credibility, Firecrawl, cache | 8 |
| §10.3 | Book-library ingestion | 9 |
| §10.11–§10.13 | Capability states, citation enforcement, eval harness | 7 |
| §11 | Memory layer | 6 |
| §12 | Deep Research | 10 |
| §13 | Council | 10 |
| §14 | Agent tasks, scheduler | 10 (mechanism in 2) |
| §15 | Skills | 10 |
| §16.1–§16.4 | Library, Writer, artifacts, export | 11 |
| §16.5 | Study groups | 10 |
| §17 | Dashboard, streak, recap, notifications | 12 |
| §18 | Entitlements, metering, credit system | 4 |
| §19 | Billing, institutional | 4 |
| §20 | Saturation, queueing, priority | 5, load test 12 |
| §21 | Security, adversarial resilience | 3 (abuse), 8 (retrieval-side), 12 (review) |
| §22 | Localization, bilingual, RTL | Cross-cutting: 7 (retrieval), 11 (export), 12 (eval) |
| §23 | Analytics, Track A integration | 12 |
| §24 | Asynchronous processing | 2 (mechanism), each phase's jobs |
| §25 | Observability, cost ledger, evaluation | 1 (logging), 4 (ledger), 12 (metrics, export) |
| §26 | API surface | Each phase ships its own routes |
| §27, §28 | Dependencies, licensing register | 1, enforced at each adoption |
| §29 | Testing, quality, CI | 1, extended every phase |
| §30 | Deployment, infrastructure | 1, 2 |
| §31, §32 | Decision log, decision records | Referenced throughout |
| §33 | Open items | Placed below |

## 14. Where each open item lands

`EULEN_BACKEND_ARCHITECTURE.md` §33 is the register. This plan does not resolve any of them; it schedules the empirical ones and names the phase that will feel each undecided one.

| §33 item | Phase | Note |
|---|---|---|
| 33.1/1 Arabic OCR acceptance gate | **9** | Gates the engine choice. **Scan capture quality is the irreversible variable and should be standardised by the operation before the first university** — a re-OCR is only compute, since page images are retained. Both halves are now implemented: the engine decision and the measured corpus are recorded in `eval/ocr/README.md`, the capture standard is `eulen/knowledge/ingestion/capture.py` with its evidence in `eval/ocr/capture-quality-v1/report.json`, and the corpus's sourcing (why e-Marefa is excluded, how Arcif frames it) is `ARABIC_OCR_CORPUS_SOURCING.md` |
| ~~33.1/2 `w_aux` calibration~~ | **Superseded 2026-09-27** | Auxiliary calls are charged exactly; hold calibration replaces it (§18.5) |
| 33.1/3 256K load test | **12** | **Input point measured 2026-09-30** — 256K is served (200/200, 0 failures). The §20.2 semaphore is settled separately by decision: DeepInfra's documented default of 200 concurrent requests per model, and since 2026-11-07 400, beneath DeepSeek's 2,500 per account (§32.103). Verify offline with `tools.load_test --verify-evidence` |
| 33.1/4 Prefix-cache measurement | **12** | **Settled 2026-09-10** — cached input priced at $0.015/M against $0.06/M; Council's trailing-role layout caches 62.4% and cuts a fan-out's input cost 46.8% (`eval/launch/prefix_cache.json`) |
| 33.1/5 Pixel-space retrieval | **Ran 2026-09-16 (discovery), 2026-09-17 (confirmatory)** | The discovery run's pre-registered rule returned *do not adopt* on the `fusion` arm; the pre-registered **confirmatory run then ADOPTED `visual+text`** — pooled Δ nDCG@10 +0.1521 [0.0966, 0.2186], Arabic +0.1332 [0.0722, 0.2014]. Pixels reach the ranker and OCR text the generator, so the `[DECIDED]` pairing was never touched. Shipped as `VisualPageSource`/`corpus_page_embeddings` (migration 0013); licensing in architecture §28 (`eval/launch/pixel_retrieval.json`, `eval/pixel/confirmatory-v1/`) |
| 33.1/6 Paper rung — Exa and Firecrawl vs. the free stack | **Ran 2026-09-18** | **CLOSED. Neither vendor is adopted on the academic rung.** Re-scoped by founder decision the same day: Elicit removed as a dependency and as a candidate, Exa named in its place. Firecrawl's `read_paper` returns an empty passage list on 81% of the papers Eulen asks about, so §10.9's passage rung went `EMPTY` on about two turns in three; Exa adds relevant material but at $7/1,000 searches against a free stack, with 60% open-access eligibility against the stack's 90%, and with student queries used to train the vendor's models on every plan below Enterprise. Two unregistered findings travel with it and are worth more than the verdict — see `eval/launch/exa_vs_firecrawl.json`. **The Firecrawl-side defect is fixed**: the rung is redesigned as abstract-level (from `search_papers`) with passage enrichment (from `read_paper`) rather than passage-only, sharing rung 3's retraction-exclusion pipeline and building a resolvable locator per identifier (§10.9) |
| 33.1/7 Web-search provider, Arabic | **Ran 2026-09-17** | **Closed. Brave primary, Tavily secondary**, on a 6.2× Arabic discovery-latency gap after the pre-registered primary metric saturated. Legal/commercial compatibility cleared for both providers the same day, with no remaining precondition. This row previously said "both behind one protocol until settled": the protocol is what made the swap a configuration value (`eval/launch/websearch_provider.json`) |
| 33.1/8 Arabic language-verification thresholds | **8** | Closed by C4 (2026-09-30): the check drops nothing, so there is no false-positive threshold to tune |
| 33.1/9 OpenAlex metered vs. snapshot | **Settled 2026-09-10** | Stay metered; the snapshot cannot win on cost at launch volume (0.88 consultations/turn, ~34,500 turns a month under the $1/day allowance). §33.1 item 9 |
| 33.1/10 Memory-layer parameters (B6) | **Closed 2026-10-03** | Values in architecture §11.5, decision §32.79; record `eval/launch/memory_parameters.json`. A where/what fact retires by context (D11, 2026-10-04) |
| ~~33.2/1 Elicit licensing~~ | **Closed 2026-09-18; dead code removed** | Elicit removed as a dependency and as a candidate by founder decision. The dead provider module, its setting, its pacing row and every directly related reference are deleted. Item 2 is closed too: Deep Research is charged the exact cost of its calls |
| ~~33.2/2 Mach Deep Research allowance~~ | **Closed 2026-09-27** | One run per rolling 5 days, by founder decision; a run is metered step by step, so Mach's window can start one |
| 33.2/3 Arabic specialist index | — | Licensing conversation; the free path works |
| ~~33.2/4 Memory on university/major change~~ | **Closed 2026-09-29** | Facts are anchored to the university and major they were learned under (migration 0020); whether one applies is computed from the profile at read time, so a change writes nothing and changing back restores (§11.7, §32.46). The interim it replaces was never wired to the profile edit |
| ~~33.2/5 Bucket capacities if `w_aux` is high~~ | **Closed 2026-09-27** | Capacities re-decided against an exact worst case of half the tier's price |
| ~~33.2/6 Study-group attribution and permissions~~ (A4) | **Closed 2026-09-29** | Ratified as built — per-participant attribution, no pooling, owner/contributor/reader — after a fresh review against pooled, sponsor and allowance models (architecture §32.55). The review's fixes are in the row below |
| ~~33.2/7 No-result monitoring run billing~~ | **Closed 2026-09-29** | A check that completed is charged, silence included; one that could not read its target is released and is Eulen's, bounded by the absorbed budget (§14.3, §18.9, §32.78) |
| ~~33.2/8 Per-tier web-search caps~~ | **Closed 2026-09-27** | Idle 13/45, Mach 34/112, Escape 83/270 credits, inside the worst-case bound |
| ~~33.2/9 `economics/` models one pool~~ | **Closed** | `economics/` models the web-search pool as its own buckets |

Items that are **not** from §33 are scheduled the same way, because they were found during
implementation rather than by the decision round and would otherwise have no home:

| Item | Phase | Note |
|---|---|---|
| Mach Deep Research against the 5-hour window (§33.2/2) | **Closed 2026-09-27** | A run weighed 663.132 credits against Mach's 416-credit 5-hour window, so every Mach attempt was refused as `exceeds_window`. Resolved by the exact-cost ledger (§12.5): a run holds only its opening steps and its report, and each later round as it comes, so a Mach run starts; `deep_research_plus_run_cap_per_5d` = 1 is the allowance |
| Study-group thread sharing (§16.5, §32.55) | **Closed 2026-09-26** | Built as architecture §16.5.1 specifies (migration 0016): a creator shares their own thread through a group; every member reads it, a `contributor` or the owner posts, and each message records its author; edits and regenerations are the author's alone; the live `study_group_membership` gate suspends a participant who drops to Idle; appends to a thread and changes to a group's membership are serialised by row locks. Founder decisions of the same day extended the scope to owner deletion, leaving, reports and member display names, and excluded memory and automatic personal-material retrieval from any answer a group reads. Two defects found on the way were fixed with it: Deep Research reports and task results were published as a new root that hid the whole conversation, and the unused `chat.service.fork` was removed |
| Shared-thread awareness, Queue/Steer/Stop, departures (§7.9, §16.5.1, §32.74) | **Closed 2026-09-26** | Founder direction of the same day, built with migration 0017. The model now knows it is in a shared thread — the group, participants, roles, authorship and the current asker — with the asker's profile kept and marked private. Stop actually stops (it previously changed a status and let the answer run on, then charged it in full) and charges only the work performed. Every turn runs on the new interactive worker and the request follows it, so a disconnect or deploy no longer ends an answer. Queue is the default, Steer interrupts and runs next, the owner's `members_may_steer_others` binds the owner too, and queued text is visible to the thread and moderated by its creator and the group's owner. A departing participant keeps an exact snapshot; paid work in flight follows its payer; export follows reading and pin refuses another student's own upload. Found and fixed on the way: `TurnRunner` held an attachment budget it never read (removed), and a context refusal left a stored message behind — it now refuses before anything is written |
| Diagrams in DOCX exports (§16.4.1) | **Closed 2026-09-27** | DOCX now embeds every diagram PDF does. A chart is rasterised by the stack's own WeasyPrint — drawn as a one-page PDF and rendered to PNG by PDFium (`pypdfium2`, now a declared runtime dependency; `ingestion/ocr.py` already imported it undeclared) — so the DOCX chart is the PDF's chart, Arabic labels shaped by the same fontconfig match. `resvg` was evaluated and rejected: its font fallback ignores weight and would set Arabic labels in whichever installed face comes first. Found and fixed on the way: **Mermaid could never have embedded correctly** — its flowchart and class-diagram labels are HTML in `foreignObject`, which WeasyPrint does not draw, so a configured renderer would have put empty boxes in every PDF; the hosted browser now returns a PNG of what it drew, used by both formats, from one session per export. Mermaid is pinned to 11.17.2 (it was a floating `@10` from the CDN), reaches the browser as a call argument rather than as page markup, and no longer logs a parse error's quoted specification; the browser endpoint is scrubbed from logs like `BROWSER_CDP_URL`; the API process's unused renderer is removed. The browser itself is the next row |
| Diagrams everywhere else (§16.4.1): the browser, slides, chat, clients | **Closed 2026-09-27** | Completes the diagram row above, by founder direction of the same day. **Browser:** Eulen's own `diagram-browser` service — Playwright's server image, pinned by digest to `uv.lock`'s release, private, behind a secret path, a fresh browser per export — selected over Browserless (hosted: a new vendor processing students' content; self-hosted: SSPL) and Browserbase (the same objection), and over a bare CDP container, which Chrome will not serve by DNS name; Mermaid is vendored and integrity-checked, so rendering needs no internet. `DIAGRAM_RENDER_CDP_URL` is replaced by `DIAGRAM_RENDER_BROWSER_URL`, set on `worker-long-running` (`OPERATIONS.md` §1). CI renders every Mermaid test through the image itself. **Slides:** a slide holds one diagram, beside its bullets (mirrored for Arabic) or alone, embedded in PPTX and PDF by one fitting rule, with the labelled source where there is no picture; a PDF deck now uses PPTX's 10 × 7.5 in page. **Chat:** region A teaches every surface the one fence format (170 tokens); every answer's diagram blocks are judged server-side — `MessageResponse.diagrams`, `CouncilTakeResponse.diagrams` and a `diagrams` SSE event — so an invalid or cut-off block is shown as code, never drawn; a report's fenced diagrams export as diagrams. **Clients:** `GET /v1/capabilities/diagrams` publishes the exact Mermaid release, its npm integrity and its configuration, which a client pins and passes verbatim, and charts have one renderer — the server's SVG, carried in chat and served to Writer by `POST /v1/diagrams/preview`. Found and fixed on the way: a chart accepted `NaN`/`Infinity` and negative or all-zero pie shares, and only Mermaid was held to the length bound (renamed `diagram_max_characters`); a slide with no bullets kept an empty "Click to add text" placeholder; Arabic speaker notes were not marked right-to-left. **No Eulen web client exists in any repository yet** (`aimware-frontend` is Track A's): the contract above is what it implements when it is built |
| Free-stack topology under equal weights (§10.7) | **Closed 2026-09-27** | Settled on the production-visible order, after the composition defect below was fixed. **PubMed is removed from the English plan**: removing it raises English nDCG@10 by +0.0861 [+0.0562, +0.1183] under the reference tie order and by +0.0979 [+0.0632, +0.136] in the worst case over every tie the credibility signals could order, precision@10 rises +0.066 [+0.034, +0.1] and never falls under any tie order, all ten disciplines improve (medicine +0.0786, social sciences +0.1665), and more distinct relevant works reach a page — 206 against 173. Crossref and OpenAlex are each essential (−0.1252 [−0.1734, −0.0811] and −0.1802 [−0.2379, −0.1266]). The provider module, its tests and its pacing row stay registered: it is the surface a *measured* per-query topic route would re-enter through. Record `eval/launch/free_stack_production.json`; rationale `plans.py`; architecture §10.7. Founder instruction, 2026-09-27 |
| Academic rung ordering: credibility outweighs the fused relevance score (§10.7) | **Closed 2026-09-27** | Fixed at the root by composition, not by rescaling. `candidate_ranking.rank` orders by relevance first and lets §10.7's signals order only passages whose fused scores are identical, so relevance survives everywhere it expresses a preference and no `[0, 1]` figure is ever added to a `1/60` one; `fusion.py` states why the fused score is ordinal and not composable, `credibility.py` documents the refinement, and that is also what makes the order replayable and measurable at all. Both halves are now asserted against a real database — a heavily cited work cannot overtake one the spine separates, a tie is decided by the better source, and a tie on both keeps the fused order — and the record's tie envelope bounds the refinement's metric effect. Founder instruction, 2026-09-27 |
| External rungs: the unused relevance floor, and rung 4's own score (§10.7, §10.9) | **Closed 2026-09-27** | Both resolved with the row above. `relevance_floor` is removed from `AcademicSource` and `PaperPassageSource` and from their construction sites: a floor needs a calibrated relevance scale, these rungs have none, and `config/base.py` now says the floor governs the corpus rungs, whose arms are normalised onto `[0, 1]`. `PaperPassageSource` carries Firecrawl's own score onto its candidates — one vendor's numbers, never combined with another source's — so the rung's pre-rerank order is the vendor's ranking instead of a chunk id. Covered by tests. Founder instruction, 2026-09-27 |
| A4 — study-group attribution, permissions and lifecycle (§16.5, §16.5.1, §32.55) | **Closed 2026-09-29** | Ratifies per-participant attribution and the three-role permission model, proved on the ledger (every cost of a shared turn lands on its asker; a spent window blocks that member alone; a Mach member's Deep Research allowance is theirs in an Escape owner's thread). Found and fixed on the way, migration 0021: **redemption was not atomic** (one invite could admit two students, or fail as a server error) — now decided under the group's row lock; **groups were unbounded** — 10 owned per account, 50 seats per group, members plus open invites; **invites could be neither listed nor withdrawn** — `GET`/`DELETE …/invites`; **deleting an account left its groups orphaned** and its scheduled tasks running — it now leaves every group, ends those it owns, and cancels its tasks; **a removed member left no trace** — an append-only `study_group_events`, also in the platform export (§25.4) |
| Storage allowance per account (§18.11) | **Closed 2026-09-28** | 5 GB of uploads per account across chat and Library, counted once per distinct file, the same on every plan, never an upgrade prompt — confirmed by founder decision. Enforced before any hold is taken; the presigned upload signs its declared length |
| Firecrawl's catalogued price (§18.11) | **Closed 2026-09-28** | Priced at the verified plan's extra-credit rate, and at Hobby's $5.00 per 1,000 — the highest of any self-serve plan — until the account's plan is verified with `tools.firecrawl_plan`. The earlier $2.50 assumed a Standard plan nothing established |
| §18.9 Group D `activity` tracking (§32.72) | **Shipped** | §18.9 required every Group D item "tagged so it can be summed independently" and §9.4's closed `purpose` enum provided no mechanism. Resolved as a second dimension by founder decision (2026-08-27) and built in Phase 12: the closed `Activity` enum (`eulen/accounts/events/activity.py`), emitted on every ledger row (`eulen/accounts/events/tinybird.py`) and summed by `tools.ledger`. **Blocks no earlier phase**; Phase 8's own costs are marginal per-request costs, user-attributed under §18.9's rule and already carried by `purpose` |
| **C3 — the disabled cross-encoder reranker** | **Closed 2026-09-29** | §10.5's rerank stage was off because a multilingual cross-encoder on the request host's CPU measured ~2.4 s per candidate (`eval/launch/free_stack_rerank.json`) against the eight-second descent. It now ships as a **hosted, GPU-backed rerank route** behind the existing `Reranker` protocol: `retrieval_reranker_base_url` + a multilingual `retrieval_reranker_model`, with a credential reference falling back to `INFERENCE_API_KEY`, reached over the account's native `{queries, documents} → {scores}` contract exactly as the visual embedder reaches its own route. `rerank.build` selects the hosted route, else the in-process `rerankers` cross-encoder, else `NoReranker` — the honest absent state stays a real stage, never a branch at a call site (§32.44). Candidates are bounded by `retrieval_rerank_candidates` on the corpus rung as well as the external ones; the call carries its own hard timeout, so a slow route degrades the *ordering* rather than consuming the rung's deadline; every failure path keeps the produced order; each call logs candidate count, latency, outcome and input tokens for §25.3. Reranking stayed platform-borne at the time; since 2026-10-15 a billed rerank is charged to the action that asked for it (Architecture §32.83). Covered by `tests/eulen/knowledge/test_rerank.py` and `test_ranking.py`. Architecture §10.5, evidence `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §2 |
| **C4 — free-stack evaluation and observability limitations** | **Closed 2026-09-30** | The seven limitations `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §10 named were each investigated to a measurement (§12), and the held-out round they produced found a defect, resolved in §13. **The defect:** a language check dropped every English work from an Arabic question's results, which cost the Arabic plan 0.146 nDCG@10 against the stack it replaced. **The resolution:** retrieval is language-agnostic — the student's language no longer constrains the retrieval or source language; the same English-first plan serves every question (OpenAlex-en + Crossref-en, plus one Arabic-native OpenAlex call for an Arabic question), chosen by a pre-registered rule (`eval/papers/FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md`, `eval/launch/free-stack-v2/decision.json`). Held-out Arabic nDCG@10: **0.437 vs 0.233** (fused page, n = 100) and **0.657 vs 0.468** (reranked, n = 95); English improves too (+0.038 [+0.017, +0.061]). DOAJ, arXiv, Springer and PubMed were each tried beside the plan that ships and are parked. All 100 English questions are graded. `detected_language` is now filled from the message's script. Also built: a held-out split, per-provider latency in production logs, credibility signals recorded and replayed exactly, the router measured inside its turn. **Left to the founders, stated plainly:** the router skips retrieval for 18.5 % of questions, adds a p50 of ≈ 7 s and can run away to its output ceiling; the credibility refinement measured a null (+0.0008) and was kept; OpenAlex's daily allowance (default 900, `OPENALEX_DAILY_SEARCH_CALLS`) is the capacity constraint and raising it is a budget line (§13.8). **Re-opened 2026-10-01:** CORE and Semantic Scholar were added as first-class providers and the plan re-evaluated from first principles on a sealed set (`eval/launch/free-stack-v3/decision-confirm.json`): A4 stands by the pre-registered rule because both new providers fail the availability gate (lower bounds 0.875 and 0.858 against 0.90); with the gate waived an eight-source plan would beat it by +0.125 Arabic / +0.103 English nDCG@10. **Decided by the founders 2026-10-01 and built:** CORE and Semantic Scholar are a best-effort enrichment tier above A4 (+0.123 Arabic, +0.106 English where both answer; default wait 0.5 s; off until named, A4's page whenever they fail), and the rerank depth is a setting per language — the evidence did not establish 80 for Arabic, so both stay at 40 (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §15). **Left to the founders:** the vendors' terms — Semantic Scholar's two licence texts disagree on commercial use and CORE requires a licence for a monetised product — before either is named in `RETRIEVAL_ENRICHMENT_PROVIDERS`, and the attribution each requires (§15.6) |

## 15. The one thing that was on the critical path — resolved

Nothing is on the critical path by omission any more. The one item that was — Phase 4's separate web-search quota (§18.2) — was closed by founder decision on **2026-09-27**, and is recorded here rather than left as a standing warning.

`economics/` now models the web-search pool as its own pair of buckets beside the general pool and the overage ledger (`economics/eulen_economics/buckets.py`), and the per-tier numbers are decided and inside §18.1's exact worst-case bound: **Idle 13 / 45, Mach 34 / 112, Escape 83 / 270 credits** (5h / 5d), each request charged its catalogued vendor price from that pool — Brave at $0.005 a request today. §33.2 items 8 and 9 are closed, and no phase waits on a number this plan does not have.

---

*End of document.*
