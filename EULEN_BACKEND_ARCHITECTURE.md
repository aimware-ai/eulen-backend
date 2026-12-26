# Eulen — Backend Architecture

**Status:** Finalized architecture specification
**Applies to:** The Eulen backend (`eulen.ai`) — Delivery Track B, as scoped in `AIMWARE_CONCEPT.md` §4
**Does not apply to:** The Aimware Labs marketing website backend (Track A) — a separate system, separately architected in `AIMWARE_BACKEND_ARCHITECTURE.md`, whose verbatim snapshot is pinned in this repository (`AIMWARE_BACKEND_ARCHITECTURE.provenance.md` records its origin, revision and refresh procedure; the authoritative copy remains Track A's). No code, schema, or domain model is shared between the two; the only link is the one-way analytics feed specified in §23.
**Document role:** This is the authoritative, implementation-ready backend architecture specification for Eulen. Where `AIMWARE_CONCEPT.md` §4 established *what* Eulen is and `EULEN_UX_BLUEPRINT.md` established *what it does*, this document establishes precisely *how the backend is built* to satisfy both.

**Companion documents, and what each remains authoritative for:**

| Document | Remains authoritative for |
|---|---|
| `AIMWARE_CONCEPT.md` §4 — the founders' text, whose original is this repository's copy since 2026-12-23; `AIMWARE_CONCEPT.provenance.md` records where it came from and what has superseded it | Every `[DECIDED]` product/architecture constraint it carries, until a newer founder decision supersedes one. Never relitigated here. |
| `EULEN_UX_BLUEPRINT.md` | Product/UX behaviour, surfaces, journeys, entitlement *shape* |
| `EULEN_MEMORY_ARCHITECTURE.md` | The memory layer's storage model and lifecycle (§11 restates and never supersedes it; a newer founder decision may) |
| `EULEN_UNIT_ECONOMICS.md` + `economics/` | Every credit value, cost figure, margin and discount number (§18, §19 read from them) |
| `EULEN_REPO_RESEARCH_SYNTHESIS.md` + `docs/evaluations/diligence/` | The source-level evidence behind §9, §10, §12, §21's implementation choices |
| `ACADEMIC_SOURCE_RESEARCH.md` | The verified capability and pricing of every external knowledge source |
| `INFERENCE_PROVIDER_COMPARISON.md` | Provider pricing, uptime telemetry, and the model recommendation |
| `USAGE_LIMIT_RESEARCH.md` | The dual rolling-window enforcement algorithm's derivation |
| `EULEN_VOICE.md` | Every user-visible string this backend emits |
| `docs/integration-eulen.md` — the v1 contract exactly as Track A last published it, pinned verbatim in this repository; Track A removed the file from `aimware-ai/aimware-backend` at `5d53a70`, and `docs/integration-eulen.provenance.md` records the revision, hashes, refresh procedure and Eulen's conformance status | The v1 webhook contract §23 implements against — owned by Track A, not by this document |

---

### How to read this document

Every substantive item below carries exactly one tag. The distinction is load-bearing: this document must never read as having invented a founder decision, nor as having left an engineer without an answer.

| Tag | Meaning |
|---|---|
| **[DECIDED]** | A founder decision — carried from `AIMWARE_CONCEPT.md` §4, `EULEN_UX_BLUEPRINT.md`, `EULEN_MEMORY_ARCHITECTURE.md` or `EULEN_UNIT_ECONOMICS.md`, or taken directly and dated inline. A hard constraint this document implements and never relitigates, except where an item is marked *revisitable on proven benefit by Founder decision*; such an item is implemented as written until that decision is made. Where two `[DECIDED]` items conflict, the later one governs and the earlier is superseded, per the precedence rule below. The source — and the date, where it supersedes something — is cited inline. |
| **[DERIVED]** | A necessary, non-optional consequence of one or more `[DECIDED]` items — the only way to satisfy a decision already made, not a new decision. The decision it derives from is cited. |
| **[ARCHITECTURE]** | Settled *here*, at implementation depth, because the upstream documents delegated it or were silent and implementation cannot proceed without an answer. Every one has a record in §32 stating the constraint that determines it and the alternatives ruled out. Founders may overturn any of these at any time and without notice; none contradicts a current `[DECIDED]` item. |
| **[EVIDENCE]** | A verified external fact (a price, an API shape, a benchmark, a licence) that constrains a decision. Traceable to a research document at the repository root or in `docs/evaluations/`. |
| **[OPEN]** | Genuinely unresolved. Not resolved here. Listed in full in §33 with what it blocks and what would close it. |

**§31 is the consolidated decision log**; **§32 carries the decision records** behind everything tagged `[ARCHITECTURE]`; **§33 is the complete open-items register.** A tag of the form **[ARCHITECTURE — §32.7]** is a cross-reference into that record.

### Precedence — the rule that governs every other

**Authority runs by decision, not by document.** No document in this project outranks a founder decision, and no document's authority survives a founder decision that contradicts it.

1. **The latest valid founder decision wins, absolutely.** Where a founder decision conflicts with any statement, requirement, or prior decision in any document — this one, `AIMWARE_CONCEPT.md`, `EULEN_UX_BLUEPRINT.md`, `EULEN_MEMORY_ARCHITECTURE.md`, `EULEN_UNIT_ECONOMICS.md`, or anything else in the repository — **the founder decision governs.** This holds regardless of which document carries the conflicting statement, how authoritative that document is on its own subject, how a tag inside it reads, or whether it has been updated to match. There is no exception, no document-level override, and nothing to dispute.

2. **Between two founder decisions, the newer supersedes the older.** A later decision replaces an earlier one on the same subject immediately, without needing the earlier one to be edited, withdrawn, or acknowledged first. A superseded decision stays on the record marked as superseded — §32.57 is the pattern — because the reasoning stays useful even once it no longer binds.

3. **A document that has not caught up is stale, not authoritative.** When a founder decision supersedes a statement elsewhere, that statement is stale **from the moment of the decision**, not from the moment someone edits the document. Updating the source document is housekeeping; it is not the act that confers authority. §33.4 lists every statement currently in that condition. Reading a stale statement as still binding is the error — the newer decision was never in question.

4. **Below founder decisions, documents divide by subject.** `EULEN_UX_BLUEPRINT.md` governs *what the student experiences*; this document governs *how it is built*; each companion document in the table above governs its own subject. That division settles ordinary questions of scope between documents. It never settles a conflict with a founder decision, because rule 1 has already settled it.

5. **Anything tagged `[ARCHITECTURE]` yields to all of the above.** Those are this document's own decisions, taken where the founders had not decided. A founder decision on the same subject supersedes one immediately and without notice.

---

## 1. Scope Boundary

This backend serves the Eulen product and nothing else. Its functional areas:

1. **Identity, accounts, onboarding and entitlement** — end-user auth, optional profile, plan state, institutional seats (§5, §18, §19).
2. **The conversation system** — threads, branching, soft delete, attachments, streaming generation (§7).
3. **The inference layer** — context assembly, the managed-provider client, reasoning temperature, admission control (§8, §9, §20).
4. **The retrieval / knowledge layer** — the book library, the academic source stack, Firecrawl, web search, citation grounding (§10).
5. **The contextual memory layer** (§11).
6. **Escalated and agentic capability** — Deep Research, Council, agent tasks, skills (§12–§15).
7. **The workspace** — Library, Writer, artifacts and export (§16).
8. **Retention surfaces** — Dashboard, streak, weekly recap, notifications (§17).
9. **Billing** — Stripe subscriptions, overage credits, institutional invoicing (§19).
10. **Security and abuse prevention** (§6, §21).
11. **Platform analytics** — Tinybird ingestion, and the one-way signed feed to Track A (§23).

**What this backend explicitly does not include:** any marketing-site content management, any Research/News/Legal CMS surface, any staff-facing editorial tooling, and any financial *reporting* console. Those are Track A's four functional areas (`AIMWARE_BACKEND_ARCHITECTURE.md` §1) and must never be duplicated here. Eulen emits usage/health events to Track A and answers a reconciliation query; it does not render a business dashboard. **[DECIDED — `AIMWARE_CONCEPT.md` §2.2, §3.3]**

**Platform scope.** Eulen launches **web-only** (Rollout Stage 1: TypeScript + Vite + shadcn/ui). Native mobile (Stage 2, Swift/Kotlin) and desktop (Stage 3, Tauri) remain in Track B's *design* scope, which binds this backend in exactly one way: **every capability is exposed through the HTTP/SSE API in §26, never through web-only mechanisms**, so a native client is a new consumer of the same API rather than a backend change. **[DECIDED — `AIMWARE_CONCEPT.md` §4.12, its "shadcn/ui" superseded 2026-12-04 (§33.4); the API-shape consequence is DERIVED]**

**One model, no selector.** The initial release ships as a single model with no model picker, no variants, and no "powered by" line anywhere in the product or the API. **[DECIDED — §4.1, §4.2.1, `EULEN_VOICE.md` §2.1]**

---

## 2. Architectural Overview

### 2.1 Shape

Eulen's backend is a **Python 3.13 / FastAPI application**, deployed as **one codebase running in three process roles** — an HTTP/SSE API process, an async worker process, and a scheduler process — against **Railway Postgres** (primary store, the pgvector template), **Redis** (queues, token buckets, cache, generation streams), **S3-compatible object storage** (attachments, page images, exports), and **Tinybird** (append-only event analytics). Book-library ingestion runs as a **separate, batch-scheduled worker image** with its own heavier dependency set (§10.3). **[DECIDED — Python/FastAPI: `AIMWARE_CONCEPT.md` §4.13; Supabase/Tinybird: §4.4.3, the database having moved to Railway Postgres at launch (founder, 2026-10-06) with Supabase kept as the identity provider only; S3-compatible storage: §4.7.6. Process split and ingestion-image separation: ARCHITECTURE — §32.1]**

This is deliberately **a modular monolith, not a service mesh**. The eleven functional areas in §1 are Python packages with explicit internal interfaces, not independently deployed services; a twelfth package beside them, `eulen/services/`, is the platform-services tier — the code two or more blocks need and no block owns, built from the kernel and never from a block (`EULEN_MODULAR_MONOLITH.md` §3.4). Every package declares itself in a manifest whose `kind` is one of three: `KERNEL` for the fixed kernel, `PLATFORM` for that tier, `FEATURE` for a block. `CLAUDE.md` §2 makes simplicity the default lens; nothing in Eulen's scale projection (§20.4) requires independently scaling one functional area against another, and a distributed system would multiply the failure modes a single team has to reason about. The one exception is the ingestion image, separated because its resource, latency and dependency characteristics are genuinely different — not because it is a different domain. **[ARCHITECTURE — §32.1]**

```
                            ┌──────────────────────────────────────┐
   Web / (later) native ───▶│  api          FastAPI + uvicorn      │
   clients                  │               HTTP + SSE             │
                            └───────┬──────────────────────────────┘
                                    │
              ┌─────────────────────┼──────────────────────┬───────────────────┐
              ▼                     ▼                      ▼                   ▼
     ┌────────────────┐   ┌──────────────────┐   ┌──────────────────┐  ┌──────────────┐
     │ Railway        │   │ Redis            │   │ S3-compatible    │  │ Tinybird     │
     │ Postgres       │   │ queues, buckets, │   │ object storage   │  │ append-only  │
     │ + pgvector     │   │ cache, streams   │   │ (private)        │  │ events       │
     └────────────────┘   └──────────────────┘   └──────────────────┘  └──────────────┘
              ▲                     ▲
              │                     │
     ┌────────┴─────────┐  ┌────────┴──────────┐        ┌──────────────────────────┐
     │ worker           │  │ scheduler         │        │ ingest  (separate image) │
     │ ARQ async jobs   │  │ due-work dispatch │        │ parse / OCR / embed      │
     └──────────────────┘  └───────────────────┘        └──────────────────────────┘
              │
              ├──▶ DeepSeek (deepseek-flash) + gateway    ├──▶ Web-search API
              ├──▶ Firecrawl (hosted)                      ├──▶ Crossref / DOAJ / PubMed / arXiv
              ├──▶ Stripe
              └──▶ Track A webhook receiver (signed, one-way)
```

### 2.2 The request path for one chat turn

This is the single most important control flow in the product; most other sections are a detail of one of its steps.

```
1.  POST /v1/threads/{id}/messages            JWT-authenticated (§5.3)
2.  Entitlement pre-check                     §18.5 — reserve credits against BOTH token
                                              buckets before any work begins; block with
                                              honest exhaustion copy if either is out and
                                              no overage balance exists
3.  Persist the user message                  §7.2 — durable before anything expensive
4.  Route the turn                            §10.2 — structured classification: does this
                                              need grounded retrieval? does it cross the
                                              deep-research threshold? (an internal-rung
                                              model call, purpose-tagged, §9.4)
5.  Retrieve, if step 4 said so               §10.5–§10.9 — silo-scoped RAG, plus the academic
                                              stack and Firecrawl where the router selected them; each
                                              source reports a capability state (§10.11)
6.  Assemble context                          §8 — one shared 256K budget, priority-ordered,
                                              safety content never evictable
7.  Admission control                         §20 — priority class by tier; a genuine queued
                                              state is emitted on the stream if capacity is
                                              unavailable, with no ETA, ever
8.  Generate                                  §9 — streamed from DeepSeek; chunks written to
                                              a Redis stream so the client can reattach
9.  Enforce citations                         §10.12 — every quoted span verified to be a
                                              literal substring of its cited chunk before the
                                              answer is finalized
10. Settle the ledger                         §18.6 — reconcile the reservation against real
                                              usage from the provider's `usage` block
11. Post-turn async work                      §11.3 memory lifecycle, §17 streak/recap
                                              counters, §23 analytics, §25 cost ledger —
                                              all off the response path, none blocking
```

**Steps 2, 3, 9 and 10 are non-negotiable and non-skippable.** Step 2 is what makes the per-user worst-case cost a closed-form number (`EULEN_UNIT_ECONOMICS.md` §4). Step 3 is what makes acceptance durable. Step 9 is what turns `EULEN_UX_BLUEPRINT.md` §6.2's citation promise into a guarantee rather than a prompt. Step 10 is what keeps the credit model honest against actuals. **[DERIVED]**

### 2.3 Boundary with Track A

One-way, push-only, signed. Eulen sends usage and health events to Track A's receiver (§23) and exposes one read-only reconciliation endpoint Track A's nightly job calls. Eulen consumes nothing from Track A and shares no database, no auth, and no domain model with it. Track A owns the contract; Eulen implements it as published. **[DECIDED — `AIMWARE_BACKEND_ARCHITECTURE.md` §7.2, §14.2]**

---

## 3. Technology Stack Summary

| Layer | Choice | Basis |
|---|---|---|
| Language | Python **3.13** | [ARCHITECTURE — §32.2] |
| Web framework | **FastAPI** (async), served by **uvicorn** | [DECIDED — §4.13] |
| Validation / schemas | **Pydantic v2** | [DERIVED — FastAPI's native model layer] |
| Primary database | **Railway Postgres (the pgvector template) over Railway's private network.** Supabase was the original plan; portable to any managed Postgres by connection string | [DECIDED — §4.4.3, superseded for the host by the founder's 2026-10-06 deployment; ARCHITECTURE — §32.67] |
| DB access | **SQLAlchemy 2.x (async)** + **Alembic**; standard Postgres and pgvector only, no vendor-proprietary features | [ARCHITECTURE — §32.3, §32.67] |
| Identity provider | **OIDC/JWT verification behind an internal interface.** Supabase Auth at launch (email/password, Google, Facebook); swappable without touching the domain model | [ARCHITECTURE — §32.4, §32.67] |
| Object storage | **S3-compatible** — Cloudflare R2, **private**, short-lived presigned URLs | [DECIDED — §4.7.6 (S3-compatible); ARCHITECTURE — §32.5 (provider, access policy)] |
| Cache / queues / buckets / streams | **Redis** (Railway service on the private network, `redis://` to a `*.railway.internal` host; TLS `rediss://` for any other provider) | [ARCHITECTURE — §32.6, amended 2026-10-06] |
| Background jobs | **ARQ** (asyncio-native, Redis-backed) | [ARCHITECTURE — §32.7] |
| Scheduling | **Postgres-backed durable schedule table** + dispatcher; never cron | [ARCHITECTURE — §32.8] |
| Inference provider / model | **DeepSeek** serving **`deepseek-flash`** (chat); every other model through the **model gateway** (OpenRouter) | [DECIDED — founder, 2026-11-07, §32.103] |
| Inference client | **`openai`** SDK against DeepSeek and the gateway, under a thin Eulen-owned serialization layer | [EVIDENCE + ARCHITECTURE — §32.9] |
| Context ceiling | **256K tokens**, one shared budget | [DECIDED — §4.2.3] |
| Structured LLM output | JSON-object mode with the schema inlined, **`json-repair`**, Pydantic-validated | [ARCHITECTURE — §32.10] |
| Research-paper retrieval | **OpenAlex, DOAJ, Crossref, PubMed/PMC, arXiv, Springer** — free/open-access only; Elicit removed as a candidate 2026-09-18 (§10.8) | [DECIDED — §4.4.1, §4.4.2] |
| Web scraping | **Firecrawl**, hosted API only, never self-hosted | [DECIDED — §4.10.1; licence constraint §28] |
| Web search | **Brave** primary, **Tavily** secondary, behind one internal interface | [ARCHITECTURE — §32.11, decided 2026-09-17] |
| HTML→text extraction | **`trafilatura`** | [EVIDENCE — synthesis §2.5] |
| Document parsing (ingestion) | **Docling** as the structural parser; **Azure AI Document Intelligence** (`prebuilt-layout`) as the OCR engine, chosen by the Arabic acceptance gate | [ARCHITECTURE — §32.12, §10.3.4; gate run 2026-09-30] |
| Reference extraction | **Grobid** (separate small JVM service) | [ARCHITECTURE — §32.13] |
| Embeddings | Provider-served embedding model, dimension ≤ 2000 | [ARCHITECTURE — §32.14] |
| Reranking | **hosted GPU rerank route** (`rerankers` retained as the in-process alternative) | [EVIDENCE — synthesis §4.3; ARCHITECTURE — 2026-09-29] |
| Payments | **Stripe** (sole processor), official `stripe` SDK | [DECIDED — §4.9.4] |
| Transactional email | **Resend**, behind an internal mail interface; account emails rendered by the backend and handed over by the identity provider's send-email hook | [ARCHITECTURE — §32.15; DECIDED — founder D20, §32.115] |
| CAPTCHA | **Cloudflare Turnstile** | [ARCHITECTURE — §32.16] |
| Product analytics sink | **Tinybird** | [DECIDED — §4.4.3] |
| Internal reporting feed | Signed webhook to Track A, contract v1 | [DECIDED — `AIMWARE_BACKEND_ARCHITECTURE.md` §7.2] |
| Error monitoring | **Sentry** | [ARCHITECTURE — §32.17] |
| Export rendering | `python-docx`, `openpyxl`, `python-pptx`, **WeasyPrint** (PDF) | [ARCHITECTURE — §32.18] |
| Dependency management | **uv** | [ARCHITECTURE — §32.2] |
| Lint / format | **ruff** | [ARCHITECTURE — §32.2] |
| Type checking | **mypy --strict** | [ARCHITECTURE — §32.2] |
| Testing | **pytest**, `pytest-asyncio`, `factory_boy`, `coverage`, **`ragas`** (retrieval eval) | [ARCHITECTURE — §32.19] |
| Pre-commit | **pre-commit** | [ARCHITECTURE — §32.2] |
| CI | **GitHub Actions** | [ARCHITECTURE — §32.2] |
| Deployment | **Railway** | [DECIDED — §4.4.3, "preferred if feasible"] |

**Runtime version.** Python 3.13 is chosen because every dependency in §27 supports it, and because it matches the runtime Track A already standardised on — one Python version across the lab's two backends. Python 3.14 is deliberately not taken: several ingestion-side dependencies (the OCR/VLM candidates in §10.3) carry native wheels whose 3.14 coverage is not uniform, and the ingestion image must run the same interpreter as the API image to keep one lockfile. **[ARCHITECTURE — §32.2]**

---

## 4. Data Layer

### 4.1 Primary database

**Postgres with pgvector enabled.** Supabase was the committed data layer (`AIMWARE_CONCEPT.md` §4.4.3) and ships pgvector natively; the deployed database is Railway's pgvector template, reached over its private network, which Railway's default Postgres template is not (it carries no extensions), which is precisely why `EULEN_MEMORY_ARCHITECTURE.md` §2.1 could specify the memory layer with "zero new database technology." The same reasoning extends to retrieval: the book-library chunk store, its embeddings, the memory store, and every transactional table live in **one Postgres instance**, not a Postgres-plus-dedicated-vector-database split. **[DECIDED — §4.4.3; the single-store consequence is ARCHITECTURE — §32.20]**

**Supabase is not a platform Eulen is built into — and since 2026-10-06 it is not the database host at all, only the identity provider, and that is Supabase's open-source Auth server run by Eulen on Railway, not a Supabase project (`OPERATIONS.md` §7, *Identity: self-hosted Supabase Auth*).** The schema uses **only standard PostgreSQL plus the pgvector extension** — no Supabase-proprietary extensions, no `pg_net`, no database functions invoked as application logic, no PostgREST, and no RLS as an authorization boundary (§32.21). The database is therefore movable to Railway Postgres, or any managed Postgres offering pgvector, by changing `DATABASE_URL` and running the same migrations. **[ARCHITECTURE — §32.67]**

Access is through **SQLAlchemy 2.x async** with **Alembic** migrations. Supabase's client libraries and its PostgREST surface are used for **nothing**: all database access goes through the application's own typed models over a direct Postgres connection. **[ARCHITECTURE — §32.3]**

**Row-Level Security is not the enforcement boundary.** Every query runs as the application role and every tenant filter is applied in application code, tested per endpoint. RLS is enabled only on tables Supabase Auth itself owns. Making RLS the authorization mechanism would place the security boundary in policy SQL the application's own tests do not exercise, and would fight the pooled service-role access pattern a FastAPI backend uses. **[ARCHITECTURE — §32.21]**

### 4.2 Schema domains

Tables are grouped by the functional area that owns them. One package owns each group; no package writes another's tables directly. Every table carries `created_at timestamptz not null default now()`; every user-scoped table carries an indexed `user_id uuid not null`.

**Identity & entitlement** (`accounts`)

| Table | Purpose | Notable columns |
|---|---|---|
| `users` | One row per account. **`id` is an Eulen-owned UUID, never the identity provider's subject** (§32.67) | `id`, `email`, `email_asserted_at timestamptz null` (when the provider issued the token `email` was taken from; an older token's address is not taken, §5.2), `email_verified_at`, `institutional_email_detected bool`, `role enum('student','lecturer','researcher') null` (§5.5), `display_name null`, `residence null`, `country null` (ISO 3166-1 alpha-2, one the catalogue covers), `university_id null`, `major_id null` (never without a university), `academic_year null` (1–6, a student's only), `context_changed_at timestamptz null` (when `university_id` or `major_id` last changed to a different entity; read only by the memory extraction job, §11.7), `preferred_language enum('en','ar')`, `reasoning_default`, `council_reasoning_default`, `web_search_enabled bool`, `sounds_enabled bool default true` (whether the client plays interface sounds; stored, returned and never acted on by the server, D4), `reduce_motion bool default false` (whether the client reduces motion even when the device does not ask it to; stored, returned and never acted on by the server, D10), `timezone null`, `study_reminder_time time null` (when, on their own clock, to be reminded to study; null is no reminder, §32.142), `deleted_at null` |
| `user_identities` | Maps an external identity onto a Eulen account; one account may hold several | `user_id`, `provider`, `provider_subject`, `linked_at` — unique on `(provider, provider_subject)` |
| `consents` | What an account agreed to, one row per version of the texts, only ever added (§5.7) | `user_id`, `version date` (unique together), `language`, `terms`, `privacy_policy`, `processing_abroad`, `adult` (a check holds all four true), `accepted_at` |
| `universities`, `majors` | Normalised reference entities. The curated rows are the academic catalogue's, written only by its import (§32.127); the uncurated ones are free text typed before the catalogue existed, folded onto the curated row that claims their name when it arrives | `id`, `canonical_name_en null`, `canonical_name_ar null` (one of the two is always held; a name is never translated), `country`, `aliases text[]`, `curated bool`; a university also `logo null` `grading jsonb null` (how it marks, from its own regulations) and `handbook jsonb null` (what it publishes about studying there, each claim with its source, §8.3.2) |
| `programmes` | One major as one university teaches it — what a profile may pick (§5.4, §32.127) | `university_id`, `major_id` (unique together), `faculty_en null`, `faculty_ar null` |
| `courses` | One university's course, any student's to open (§32.127). Never deleted: a course a later import leaves out is withdrawn, so what was filed under it stays | `university_id`, `code null` (unique per university where present), `name_en null`, `name_ar null`, `credit_hours null`, `outline jsonb null` (what its university publishes of it: description, topics, outcomes, assessment, textbooks, source), `match_key` (unique per university among code-less courses), `search_key`, `withdrawn_at null` |
| `programme_courses` | A programme's study plan: which courses, and where the plan puts them | `programme_id`, `course_id` (the key), `year null` (1–7), `semester null` (1–3) |
| `exams` | An exam date the person typed, on every plan (§32.130). Never the university's; at most 200 a person | `user_id`, `course_id null` (an exam outside the catalogue has none), `title`, `on_date`, `at_time null` (wall-clock, in `timezone`), `timezone`, `updated_at` |
| `catalogue_imports` | Which bundled catalogue is loaded, so a deploy loads it once (§32.128) | `source` (the key), `digest` |
| `subscriptions` | Current plan state | `user_id`, `tier enum('idle','plus','pro','max')`, `billing_interval enum('month','year') null`, `status enum('active','past_due','paused','institutional')`, `stripe_customer_id null`, `stripe_subscription_id null`, `institution_seat_id null`, `current_period_end null` |
| `entitlement_snapshots` | Append-only record of every tier transition, so §19.5's pause/resume is auditable | `user_id`, `from_tier`, `to_tier`, `reason`, `at` |
| `institutions`, `institution_seats` | Institutional licensing (§19.6) | institution: `status enum('active','lapsed')` (set only by an operator, §32.101), `stripe_customer_id null` (unique); seat: `id`, `institution_id`, `activation_key_hash`, `redeemed_by_user_id null`, `redeemed_at null`, `status`, `paid_through` (the seat's own term end, which is when a redeemed seat stops — §32.101), `notice_raised_for null` |
| `institution_events` | Append-only history of an institution: every provisioning, addition of seats, key replacement, lapse, renewal and admin designation an operator made, with who acted and the evidence they relied on, and every Stripe report on the institution's own invoice (§32.101) | `institution_id`, `kind`, `from_status null`, `to_status`, `paid_through null`, `seats null` and `discount null` (how many seats the event issued keys for and what they were sold at; migration 0104), `actor null`, `evidence null`, `stripe_event_id null` (unique), `stripe_invoice_id null`, `admin_user_id null` and `previous_admin_user_id null` (a designation's new and replaced admin, and on `provisioned` the admin the provisioning named — the first designation, with no previous admin; set on no other kind; FKs to users, `ON DELETE SET NULL`; migration 0085), `at`. `kind` is read tolerantly: a kind this release does not know reads as unknown rather than failing the history (see §19.6) |
| `device_signals` | Abuse correlation (§6.3) | `user_id null`, `signal_hash`, `ip_hash`, `asn`, `first_seen`, `last_seen`, `count` |

**Conversation** (`chat`)

| Table | Purpose | Notable columns |
|---|---|---|
| `threads` | One conversation | `id`, `user_id`, `title null`, `title_generated bool`, `archived_at null`, `last_activity_at` (when a message was last written into it — what the student's list orders by, §26.2), `shared_thread_id null` (§16.5), `snapshot_of_thread_id null` and `snapshot_at null` (a departure snapshot, §16.5.1), `course_id null` (the catalogue course it is filed under, §32.127) |
| `messages` | Append-only message DAG (§7.1) | `id`, `thread_id`, `parent_message_id null`, `role enum('user','assistant','tool','system_note')`, `author_user_id null` (§16.5.1; null means the thread's creator), `content text not null` (never null — §9.3), `reasoning_content text null`, `deleted_at null`, `branch_root_id`, `sequence`, `copied_from_message_id null` (the original a snapshot row copies, §16.5.1) |
| `generations` | One model invocation, reattachable (§7.5) | `id`, `message_id`, `status enum('queued','streaming','complete','failed','cancelled')`, `reasoning_effort`, `purpose`, `usage_input_tokens`, `usage_cached_input_tokens`, `usage_output_tokens`, `provider_request_id null`, `error_code null`, `interrupted_by_user_id null` (who stopped or steered it, §7.9) |
| `turn_requests` | Every submission to a thread — the queue, and the record of every turn (§7.9) | `thread_id`, `author_user_id`, `kind enum('send','edit','regenerate')`, `mode enum('queue','steer')`, `status enum('pending','running','done','withdrawn','refused')`, `content`, `source_message_id null`, `parent_message_id null`, `scope jsonb null`, `skills text[]`, `idempotency_key null`, `generation_id null`, `refusal jsonb null` — at most one `running` per thread (partial unique index) |
| `message_citations` | Grounding, per quoted span (§10.12) | `message_id`, `chunk_id`, `quote text`, `char_start`, `char_end`, `verified bool` |
| `attachments` | Uploaded file, immutable, content-addressed (§7.6) | `id`, `owner_user_id`, `storage_key`, `mime`, `bytes`, `sha256`, `ingest_status`, `ingest_engine`, `page_count null` |
| `message_attachments` | Join; a fork **references**, never copies (§4.3) | `message_id`, `attachment_id` |

**Retrieval** (`knowledge`)

| Table | Purpose | Notable columns |
|---|---|---|
| `corpus_documents` | One source document (textbook, uploaded file, saved paper, cached page) | `id`, `kind enum('book','user_upload','paper','web')`, `title`, `language`, `university_id null`, `major_id null`, `licence_cleared_at null` (§10.3.1), `born_digital bool`, `preprint bool` (§22.4: a preprint server's deposit, so every rung describes it as one), `parse_engine`, `parse_confidence` |
| `corpus_chunks` | The retrieval unit (§10.4) | `id`, `document_id`, `page int null`, `bbox jsonb null`, `text`, `token_count`, `order_index`, `quality_flags text[]`, `superseded_at timestamptz null` (§10.3.6) |
| `corpus_chunk_embeddings` | pgvector; separate table so re-embedding never rewrites chunk rows | `chunk_id`, `model`, `embedding vector(N)` |
| `source_records` | Academic-source metadata + credibility signals (§10.7) | `id`, `doi null`, `external_ids jsonb`, `in_doaj bool null`, `retracted bool`, `citation_count null`, `year null`, `fetched_at` |
| `web_cache` | Shared scraped-content cache (§10.10) | `url_hash`, `url`, `content_hash`, `extracted_text`, `fetched_at`, `firecrawl_change_status`, `expires_at` |
| `retrieval_events` | Per-turn record of what was consulted and each source's capability state (§10.11) | `generation_id`, `source`, `state enum('ok','empty','absent','error','not_checked')`, `latency_ms`, `result_count` |

**Memory** (`memory`) — schema exactly as `EULEN_MEMORY_ARCHITECTURE.md` §2.1 specifies; restated in §11.2 and not varied.

**Metering & billing** (`metering`, `billing`)

| Table | Purpose |
|---|---|
| `credit_buckets` | Per (user, window) token-bucket state: `balance numeric`, `last_refill_at`, `capacity`, `refill_per_second` (§18.4) |
| `credit_ledger` | One row per metered action: `reservation_id`, `action_type`, `status`, the credits it held and was charged (physical columns `estimated_credits`, `settled_credits`), `real_cost_usd`, `credit_usd` — the dollar value of a credit when it settled — and the retention it keeps for post-turn work (§18.5, §18.6, §25.2) |
| `ledger_lines` | Append-only, one row per billable call or vendor unit: `reservation_id`, `step_key` (unique per action, so a retry never charges twice), `kind`, `attribution` (`student` or `platform`) and, for platform lines, `cause`; `price_version`, exact `usd` and `credits`, and the token, audio or vendor units it was priced from (§18.6, §18.9, §25.2) |
| `web_search_quota` | The separate web-search pool (§18.2) — structurally a token bucket over the same 5h/5d windows, but a distinct budget |
| `overage_balances`, `overage_purchases` | The third, non-time-based ledger (§18.7) |
| `stripe_events` | Raw verified Stripe envelopes, unique on Stripe event id (§19.2) |
| `seat_fallback_consents` | A student's explicit agreement that their own card carries their plan on when their seat ends: the wording version and language they read, and the tier and monthly price it named. Withdrawn, never deleted; one live per account (§19.6, §32.101) |
| `seat_fallback_charges` | One off-session fallback charge per seat per term, written and committed before Stripe is asked, with its idempotency key and outcome (`pending`, `charged`, `refused`, `abandoned`) (§32.101) |
| `outbound_events` | Track A feed outbox, unique on `event_id` (§23.3) |

**Agentic & workspace** (`agent`, `workspace`) — `scheduled_tasks`, `task_runs`, `deep_research_runs`, `council_sessions`, `council_takes`, `library_items`, `reading_positions`, `page_reads`, `documents`, `document_revisions`, `card_sets`, `exports`, `notifications`, `recaps`. Each is specified in the section that owns it (§12–§17). `library_items`, `card_sets` and `scheduled_tasks` each carry `course_id null`, the catalogue course the student filed it under (§32.127).

### 4.3 Object storage

**S3-compatible, via `boto3`, on Cloudflare R2.** Buckets are **private**; every read is a **presigned URL with a short expiry** (default 300 seconds), issued by the API after an ownership check. This is the deliberate inverse of Track A's public-read policy (`AIMWARE_BACKEND_ARCHITECTURE.md` §9.2): Track A stores anonymous-audience marketing media and needs crawlability; Eulen stores a student's own coursework, lecture recordings and scanned notes, which must never be reachable by URL guess or by an expired link surviving in a shared document. **[DECIDED — S3-compatible, §4.7.6; ARCHITECTURE — §32.5 for provider and access policy]**

Object classes, each in its own key prefix with its own lifecycle:

| Prefix | Contents | Lifecycle |
|---|---|---|
| `att/` | User attachments, immutable, content-addressed by SHA-256 | Retained indefinitely (§4.6) |
| `page/` | Rendered page images from the book library and PDF uploads, for citation highlighting (§10.12) | Retained with the document |
| `exp/` | Generated exports (DOCX/PDF/XLSX/PPTX/CSV/BibTeX/RIS) | Deleted 7 days after generation; regenerable on demand |
| `tmp/` | Files a student has sent that are still to be read: an upload (§7.7), a reference file (§16.1) | Deleted once read, and 24 hours after write in any case |
| `pic/` | Profile pictures, re-encoded into fixed sizes and named by their row, never content-addressed (§16.6) | Deleted with their picture — replaced, removed, or its account deleted; no lifecycle rule |

Attachments are **content-addressed**: two students uploading the same PDF share one object, and a forked conversation shares its parent's objects rather than copying them. This closes the unpriced fork-storage consequence the research flagged (`EULEN_REPO_RESEARCH_SYNTHESIS.md` §5.10). A shared object is written by the ingestion alone, from bytes it has verified: a presigned `PUT` names the student's own object under `tmp/`, never the shared one, so declaring a digest neither writes over another student's file nor says that somebody has it. **[ARCHITECTURE — §32.22]**

### 4.4 Redis

One Redis instance, encrypted in transit (Railway's private network, or TLS), serving six roles under separate key prefixes:

1. **ARQ job queues** (§24), including per-tier priority classes.
2. **Credit token buckets** — the atomic check-and-deduct path (§18.4), implemented as a Lua script so read-then-write is never non-atomic.
3. **Inference admission control** — the priority queue and concurrency semaphore (§20).
4. **Generation streams** — a Redis Stream per `generation_id` holding emitted chunks, so a dropped SSE connection can reattach (§7.5). TTL one hour after completion.
5. **Application cache** — routing-classifier results, entitlement snapshots, capability-state caches. Every cached value carries an explicit TTL; nothing is cached without one.
6. **Presence** — each student's session leases and last activity, what their presence was last shown as, a mirror of their chosen mode, the set of deadlines at which a presence can change by itself, and one stream of changes per viewer (§16.6). Every key expires; a flush shows everyone offline until their sessions next renew, and can hide a student but never reveal one who chose to be hidden. **[ARCHITECTURE — §16.6, 2026-12-03]**

**Redis is never the system of record.** Bucket balances mirror to `credit_buckets` on every settle, so a Redis flush degrades to a re-read from Postgres rather than granting unlimited usage; generation chunks are also persisted to `messages` on completion. **[DERIVED — §18.5's requirement that per-user worst-case cost stay closed-form]**

### 4.5 Tinybird

**Append-only event analytics.** Tinybird is committed infrastructure (`AIMWARE_CONCEPT.md` §4.4.3) and is architecturally suited to high-volume append, not single-row update (`EULEN_MEMORY_ARCHITECTURE.md` §2.8). Its role is exactly that:

- The **cost ledger stream** (§25.2) — one row per **billed call**, carrying `purpose`, **`activity`** (§32.72), **`cost_kind`**, and then whichever measure that kind has: token counts and cached-token counts for a model call, a vendor, a billing unit and a unit count for a vendor call. Real dollar cost on both, which is what keeps "how much did activity X cost" one question with one answer.
- The **memory event log** (§11.6) — fact created/edited/superseded/deleted, timestamped.
- **Retrieval telemetry** (§10.11) — per-turn source states, latencies, result counts.
- **Usage rollups** feeding §17's Dashboard widgets. (§23's `usage.window_summary` is summed from the ledger itself, one settled period at a time, §32.114.)

Tinybird is never queried on a user-facing path with a hard latency budget; Dashboard widgets read pre-materialised rollups with a documented staleness bound (§17.1). **[ARCHITECTURE — §32.23]**

### 4.6 Retention and deletion semantics

Three different deletion semantics coexist, and conflating them is a defect:

| Action | Semantics | Source |
|---|---|---|
| Delete a **message** | Soft — `deleted_at` set, hidden from the UI *and excluded from context assembly*, retained in storage for abuse investigation and audit | **[DECIDED — §4.7.3]** |
| Delete a **memory entry** from the panel | **Hard** — a real `DELETE`. A student pressing that button gets a real delete, never a soft flag | **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.2]** |
| Delete an **account** | Soft — hidden immediately from the student's own view and from Eulen's future responses; underlying data stays on the indefinite-retention posture. Idempotent: deleting again answers `204` and moves nothing (§5.3) | **[DECIDED — `EULEN_UX_BLUEPRINT.md` §9.9; `AIMWARE_CONCEPT.md` §4.17]** |
| Remove a **Library item** | Soft — `deleted_at` on the item and its document takes it out of the Library listing, retrieval, turn scoping and what a new citation may name; the stored file, page renders, chunks, vectors, OCR checkpoint, bibliographic record and every citation stay. An identical re-upload restores the same rows and ids, re-ingests nothing and charges nothing (§16.1). While it is removed it does not count toward the storage allowance, and it has to fit again to come back (§18.11, founder 2026-12-25) | **[DECIDED — founder 2026-10-16, under §4.17]** |

**What an account's deletion does remove, deliberately.** The soft delete keeps the account's record, but two kinds of row go in its own transaction, each by a decision rather than by drift: the account's reference-manager connections, whose stored vendor credentials must stop existing with the account (`reference_manager/connections.departure`), and its **announcement dismissals** (`announcement_dismissals`), hard-deleted by the founders' instruction that they are deleted when the account is deleted (D28, 2026-12-03). The dismissals are a record of which notices the student closed, nothing the retention posture exists to keep; they remain in the account export while the account exists (§25.4). This is the one exception the announcements add to the account row of the table above. **Profile pictures** are the other (§16.6): an account's pictures — the rows in its own transaction, the stored objects after it commits — are deleted with it, because a deleted account is hidden from every response, so its photograph would never be shown again and keeping it would keep a likeness of a person who asked to leave. They too remain in the account export while the account exists. Its presence ends at the same moment, and everyone who could see it is told it is offline. **And a deleted account is charged nothing more** (BLK-4, `eulen/billing/departures.py`): its seat-fallback consent is withdrawn in the deletion's own transaction, so no seat's fallback can start a charge, and once it commits Stripe is asked to end the account's own card plan at its period end — nothing refunded, as every cancellation (founder, 2026-10-22). `subscriptions.departure_end_requested_for` records the subscription Stripe confirmed it will end; the `sweep_departed_plans` schedule asks again for any deleted account whose plan in force is not that one (a Stripe outage, a checkout completed after the deletion), and a subscription event showing a deleted account's plan set to renew asks again at once.

A **system-initiated** memory supersession sets `status='superseded'` rather than deleting (`EULEN_MEMORY_ARCHITECTURE.md` §2.3). That is not an exception to the hard-delete rule — it is a different operation with a different actor.

**Physical erasure is an operator's act, never a student's route.** Indefinite retention still has to answer a *legitimate* deletion — a copyright takedown, unlawful content, a verified request the founders agree to honour — and that is decided by a person: `python -m eulen.workspace.erase --operator … --reason …` erases named Library items, or by `--digest` every account's copy of one uploaded file, deletes a stored object only once no row names it (a file still carried by a chat attachment is kept and reported), and logs who ran it and why for every item. It is the one path that destroys Library content (`library.erase_item`), and no API route reaches it (`OPERATIONS.md` §5). **[DECIDED — founder 2026-10-16]**

**Data retention is indefinite, and there is no scheduled purge job anywhere in this backend** (`AIMWARE_CONCEPT.md` §4.17). The only scheduled deletions are §4.3's object lifecycles for regenerable artifacts and ingestion temporaries, neither of which is user content. **No compliance framework is targeted** (§4.17); this document does not design one, and the revisit trigger stated there — scale beyond Jordan, or entry into a regulated market — is unchanged. **[DECIDED]**

**Data export.** `EULEN_UX_BLUEPRINT.md` §9.9 pairs deletion with export in its heading but specifies only deletion. Two different capabilities resolve that:

- **Per-artifact export, user-facing** — documents, library items, citations, in the formats §16.4 lists.
- **Full-account export, platform-side only** — an internal capability for platform analysis jobs, **not exposed to students**. Specified in §25.4. **[DECIDED — founder, 2026-08-21]**

There is no user-facing archive-everything export, and none is planned.

---

## 5. Identity, Accounts & Onboarding

### 5.1 Registration methods

Email/password plus OAuth (Google, Facebook, and comparable providers). **[DECIDED — §4.6.1]**

Institutional email addresses are accepted through **generic pattern matching**, never a curated domain allowlist. The purpose of this validation is **rejecting disposable/temporary addresses**, not verifying institutional affiliation. Detection is **purely informational**: it unlocks nothing, changes no tier, grants no status, and is never surfaced as a badge or a gate. It is stored as `users.institutional_email_detected` solely because Track A's `user.registered` event carries the field (§23.2). **[DECIDED — §4.6.1; `EULEN_UX_BLUEPRINT.md` §9.1]**

Implementation is a two-stage check at signup: (a) a maintained disposable-domain blocklist, refreshed by a scheduled job; (b) a structural heuristic for institutional-looking domains (`*.edu`, `*.edu.*`, `*.ac.*`, and comparable national patterns). Neither result blocks registration — a disposable-domain hit is an abuse signal (§6.3), not a hard rejection, because the pattern list is imperfect and a false positive would lock out a real student. **[DERIVED + ARCHITECTURE — §32.16]**

**There is no student-verification discount and no verified-student tier.** Pricing is flat across Idle/Plus/Pro/Max regardless of email status. **[DECIDED — §4.9.5]**

### 5.2 Identity provider

Authentication sits behind an internal **`IdentityProvider` interface** that takes a bearer token and returns `(provider, subject, email, email_verified, issued_at)`, verifying the token's signature, expiry, audience and issuer against a JWKS endpoint. That is a standard OIDC mechanism, not a vendor mechanism. **[ARCHITECTURE — §32.4]**

**The address is kept current from the token, and only a newer token may change it.** A token goes on naming the address as it was when issued, for the hour it lives, so after a change another device's older one would put the previous address back. `users.email_asserted_at` is when the token the address came from was issued, and an address is taken only from a token issued after it. **[DECIDED — founder, 2026-12-25; §32.148]**

**Supabase Auth is the launch implementation** of that interface — self-hosted (`supabase/auth`, run from `vendors/supabase_auth/`; chosen by measurement over Keycloak and Logto, `eval/identity_bakeoff/report.md`) — and it handles credential storage, OAuth handshakes (Google, Facebook, and Apple, Microsoft and X where the clients offer them), email verification and password reset, so this backend never stores a password hash, never implements an OAuth callback, and never mints its own long-lived session credential. This is the same reasoning Track A applied when it chose SSO over a self-hosted credential store (`AIMWARE_BACKEND_ARCHITECTURE.md` §6.1): a credential store is a security surface that must be defended forever.

**It is a launch choice, not a lock-in.** Two properties make it swappable (§32.67):

1. **`users.id` is Eulen's own UUID**, and every foreign key in the schema references it. The provider's subject lives only in `user_identities`, so changing provider rewrites one small table rather than re-keying the database.
2. **Nothing outside the `accounts` package knows an identity provider exists.** Every other package receives a resolved `user_id`.

Migrating to a different OIDC provider — or to a self-hosted one on Railway — means implementing the interface once and backfilling `user_identities`. Password-credentialed accounts would still require either a hash export or a reset flow; that residual cost is stated rather than hidden.

### 5.3 Session and authorization model

- Access tokens are short-lived provider-issued JWTs, refreshed by the client against the provider; the API validates signature, expiry, audience and issuer on every request through the §5.2 interface.
- A **`users` row plus a `user_identities` row are created lazily** on first authenticated request if absent, so an OAuth signup that never returns to the app leaves no orphan product state.
- **Every endpoint is deny-by-default.** Authorization is one dependency that resolves `(user, subscription, entitlements)` once per request from cache, required by every route except `/health` and the Stripe webhook.
- **A deleted account is refused on every route** (`account_deleted`, `403`) **except `DELETE /v1/me`**, whose principal (`require_departing_principal`) makes every other check and admits it: a repeated delete — a client retrying after a lost answer — answers `204` and changes nothing, neither `deleted_at` nor the departures (§4.6).
- **Entitlement checks are never client-trusted.** The client renders a locked control (§18.8); the server independently refuses the action.

**[DERIVED]**

### 5.4 Onboarding

**A person sets up once, in a fixed order: country, display language, theme, preferred name, role, university, major, academic year.** **[DECIDED — founder, 2026-12-21; §32.24, §32.128]** The name is always optional. What the rest require depends on the role, and `accounts.service.REQUIRED` is the one place that says so:

| Role | Country | University | Major | Academic year |
|---|---|---|---|---|
| Student | required | required | required | required |
| Lecturer | required | required | not held | not held |
| Researcher | required | optional | optional | not held |

**A university the catalogue does not hold** (founder, 2026-12-22; §32.24). A student or lecturer whose university is not listed says so (`university_unlisted: true`), and then owes neither the university nor, having none, a major; a student still owes the year. It is never held beside a university or by a researcher (a check constraint says so). Picking a university, becoming a researcher or moving to another country takes it back, so the new list is asked.

`GET /v1/me` answers `profile_missing`: the fields this account still owes, in the order they are asked. The client opens setup while it is non-empty and asks only for those. There is no stored completion flag; the answer is computed from the profile, so an account from before a field existed is asked for that field and for nothing else.

**University and major are picked from the academic catalogue, never typed** (founder, 2026-12-20; §32.127). `PATCH /v1/me/profile` takes `country`, `role`, `university_id`, `major_id`, `academic_year` and `university_unlisted`. University comes before major: **a major without a university is refused**, by the endpoint and by a check constraint; so is a major the university does not teach. An edit that touches any of these must leave everything the role requires, or it is refused whole with `profile_incomplete` and the missing fields. What the edit makes impossible is cleared, never kept: a new country clears a university elsewhere, a new university clears a major it does not teach, and a role that holds no major or year clears both. The lists are `GET /v1/catalogue/countries`, `GET /v1/catalogue/universities?country=` and `GET /v1/catalogue/universities/{id}/majors`.

**Every downstream consumer still handles absence.** An account from before setup, one that has not finished it, and a researcher who skipped both hold nulls: retrieval degrades through the silo fallback (§10.5), the user-specific prompt is assembled from what exists (§8.3), and no endpoint fails because a profile field is null. The requirement is on the profile edit alone; no other route checks it. **[DERIVED — §4.6.4]**

### 5.5 Role behaviour

Three roles, and what a person does decides what help is. **[DECIDED — founder, 2026-12-21, replacing student/teacher; §32.128]**

- **Student** (طالب): takes courses and sits exams other people set.
- **Lecturer** (مُحاضر): teaches, and writes, sets and marks exams.
- **Researcher** (باحث): works on research; no study plan, course, exam or students are assumed.

The role reaches every model that works for the person (§8.3.1), and it changes what the product offers where a surface has no meaning for the role: Courses (§32.127) are for students and lecturers, and the course endpoints answer a researcher `404`; a lecturer's course page writes exams where a student's prepares for them.

**It is still not an entitlement.** No quota, price, plan or admin visibility depends on it, and it appears nowhere in the metering path (§4.8.2). An account with no role is treated as before this decision: nothing is assumed, and nothing is hidden.

### 5.6 Changing university or major mid-use

An ordinary profile update, with three backend consequences:

1. **Retrieval scope follows immediately** — the next turn's silo selection uses the new value; the profile/entitlement cache is invalidated on write, so nothing stale survives the change.
2. **Eulen acknowledges the change conversationally** (`EULEN_UX_BLUEPRINT.md` §5.10). The backend emits a `profile.context_changed` signal the client renders in-thread. It is **not** a model-generated turn — generating one would spend a student's credits on a settings edit — so the copy is fixed and voice-reviewed rather than model-authored. **[DECIDED — the tone; ARCHITECTURE — §32.25 for the non-generative mechanism]**

3. **Memory follows the profile, and nothing is written to it.** `EULEN_UX_BLUEPRINT.md` §5.10 fixed the tone of this moment and left what happens to memory entries tied to the old university or major as a `[BEST-JUDGMENT]` mechanic. **Resolved 2026-09-29 (§11.7, §32.46):** each fact records the university and major it depends on, and whether it applies is computed from the profile at the moment it is read — so a change sets aside exactly the facts that belong to the context the student has left, deletes and rewrites nothing, and is undone by changing back. The edit stamps `users.context_changed_at`, which the memory extraction job reads to avoid filing a fact under a context it was not learned in. **[ARCHITECTURE — §32.46; `EULEN_UX_BLUEPRINT.md` §5.10]**

### 5.7 Consent

**An account agrees to the Terms and the Privacy Policy before it can be used to do anything.** **[DECIDED — founders, 2026-12-25; §32.149]** The person accepts both texts, agrees to their data being processed outside the Kingdom and passed to those who help provide Eulen (`processing_abroad` records both, which the Privacy Policy asks for together), and confirms being 18 or over. `consents` records the version, the language it was shown in and the server's time, and is only ever added to.

- **One place for every sign-up.** An account exists from its first authenticated request, whether the person used an email address, another provider's account, or came to activate an institution's key, so the step stands after sign-up and not in it.
- **`GET /v1/me` says whether to ask** (`consent.required`), why (`not_given`, `outdated`) and which version is in force. An account from before the record existed is `not_given`; one that accepted a version since replaced is `outdated`.
- **`POST /v1/me/consent`** records it. All four statements must be made, and the version must be the one in force (`consent_version_outdated`). The first record of a version stands.
- **Until then, every request that would change something is refused** with `consent_required`, by `require_principal`, before anything else about the route is asked. Every `GET` is answered. `require_principal_before_consent` marks the changes that stay open, and `test_authorization.py` lists them: agreeing, choosing the language and the time zone (no other preference), exporting work, pausing or cancelling a task (not editing or resuming one), withdrawing a queued message, stopping an answer, cancelling a Deep Research run or a Council session, opening the billing portal and ending a seat's fallback, and the two `POST`s that only show existing work, a diagram's pictures and a source's citation. `DELETE /v1/me` stays open as well. Signing out never reaches this backend.
- **Until then, nothing works for the account by itself either.** The Privacy Policy rests this processing on the consent, so its absence, `not_given` or `outdated`, stops it. A repeating task skips its occurrence and books the next one, and a finite one is held and re-checked (`consent_required`, by §14.5's two mechanisms). A queued message keeps its place and starts once its author accepts, while the rest of the group's go ahead (§7.9). No weekly recap is phrased, and no study reminder is sent.
- **The billing portal opens on the plan's cancellation alone** for an account that has not agreed and has a plan that renews, because the whole portal also raises plans. Without such a plan it opens whole, the only way to the invoices. It opens whole as well for a plan that is owed for (`past_due`): the invoice is paid there, but Stripe offers no cancellation there until it is. `?action=cancel` opens the cancellation page, which ends such a plan unpaid, so a client offers both.
- **The version in force is `accounts.consent.VERSION`**, the date the site prints on both texts. The two change together.

---

## 6. Abuse Prevention & Free-Tier Integrity

All three controls below are **MVP scope** (`AIMWARE_CONCEPT.md` §4.15) and all three sit at signup, so the rest of the product never feels adversarial (`EULEN_UX_BLUEPRINT.md` §12.5).

### 6.1 CAPTCHA

**Cloudflare Turnstile** at signup, at password reset, and at any suspicious-activity checkpoint (§6.3). Turnstile is chosen over hCaptcha/reCAPTCHA because it is free at Eulen's scale, requires no user interaction in the common case — which is what "genuinely unobtrusive" demands — and is natively supported by Supabase Auth's own signup path, so the check is enforced *by* the identity provider rather than bolted on in front of it. Verification is server-side; a failure emits an `abuse.flag_raised` event with `signal: "captcha_failed"` (§23.2). At §6.3's checkpoint, being asked is not a failure: the refusal that asks (`captcha_required`) is how a client learns to show the check, so it records the attempt and flags nothing. **[ARCHITECTURE — §32.16]**

### 6.2 Email verification gate

Full account activation requires a verified email. **[DECIDED — §4.15]** An unverified account may sign in and see the product shell but **may not consume credits**: the entitlement resolver treats `email_verified_at is null` as a hard entitlement block with its own distinct, honest copy, separate from a usage-limit block. Delivery: the identity provider sends no mail. It hands every account email — the confirmation link, a password reset, and the rest of what it can send — to the backend's send-email hook, which writes it in the student's language and Eulen's design and sends it through Resend (§32.15). **[DERIVED + ARCHITECTURE — §32.15; DECIDED — founder D20, 2026-11-23, §32.115]**

### 6.3 Device fingerprinting

**Server-side signal correlation, with a client-provided device signal as one input.** `device_signals` records, per signup and per suspicious event: a hashed client device signal (open-source FingerprintJS), a hashed IP, the resolved ASN, and coarse request-header entropy. Correlation thresholds — N distinct free accounts sharing one device signal in a window; M signups from one ASN in a window — escalate through a Turnstile challenge, then a soft block, then an `abuse.flag_raised` event with `signal: "device_fingerprint_reuse"`.

**The web app sends the signal while an account is being opened on a device, and never after.** Identical devices give one signal — a room of lab computers, or every phone of one model set up alike — so after three accounts in 24 hours the next ones are asked for the challenge, which a person passes, and only after fifty, the network's own limit, are they refused (`ABUSE_DEVICE_ACCOUNT_BLOCK_THRESHOLD`). The network correlation needs the ASN its edge supplies (`CF-ASN`) and stays silent without one. **[DECIDED — founder, 2026-12-25; §32.148]**

Stated honestly, because §21's threat model demands it: **an open-source fingerprint is evadable by a determined attacker.** It is adopted because the real target is *scripted, cheap, high-volume free-tier abuse*, where an evadable signal still raises attacker cost meaningfully, and because a commercial fingerprinting vendor is a per-MAU cost that cannot be justified before any abuse has been measured. **A commercial fingerprinting service is the named escalation path** if post-launch data warrants it; the signal is produced behind an interface, so swapping the producer changes one module. **[ARCHITECTURE — §32.16]**

### 6.4 Rate limiting

Distinct from credit metering (§18) and never conflated with it. Credit metering is an *entitlement* mechanism with user-visible, honest exhaustion copy; rate limiting is an *infrastructure* control that returns a bare `429`.

- **Auth-adjacent endpoints** (signup, sign-in, password reset, verification resend) — strict per-IP and per-email limits.
- **Every other authenticated endpoint** — a generous per-user limit a real student cannot reach, sized to stop scripted enumeration only.
- **The Stripe webhook** — a defensive limit set high enough never to drop legitimate burst delivery, on Track A's own reasoning (`AIMWARE_BACKEND_ARCHITECTURE.md` §6.3): a limiter that drops a real payment event converts a delivery into a retry.

All limits are Redis-backed (§4.4) so they hold across processes rather than per worker. With Redis unreachable a signed-in request is served uncounted; a limit that guards a secret (§19.6, §23.4), and the anonymous `GET /v1/plans`, answer `503` instead. **[DERIVED + ARCHITECTURE — §32.6]**

### 6.5 Age and identity

**An account is for people of 18 and over, and each says so once** (§5.7). **[DECIDED — founders, 2026-12-25, replacing §4.17's "no minimum age"]** Nothing verifies it and no age is collected: `consents.adult` is the statement.

---

## 7. Conversation System

### 7.1 Model

A thread is a **DAG of messages, not a list.** This is forced by `AIMWARE_CONCEPT.md` §4.7.2: editing a past message forks the conversation. Every message carries `parent_message_id`; a thread's current view is one root-to-leaf path; siblings under a shared parent are branches. **[DERIVED — §4.7.2]**

### 7.2 Durability ordering

The user's message is persisted **before** any retrieval, routing or generation work begins, and the `generations` row is created before the provider call. Same reasoning Track A applies to webhook envelopes (`AIMWARE_BACKEND_ARCHITECTURE.md` §14.5): if the expensive step fails or the process dies, the received input must survive, and the client must be able to reattach to a generation it has already been charged a reservation for. **[DERIVED]**

### 7.3 Editing, resending, regenerating

| Action | Mechanism |
|---|---|
| **Edit a past message** | Insert a new message with the *same* `parent_message_id` as the edited one; the new subtree becomes the active path. Nothing is overwritten, nothing truncated. **[DECIDED — §4.7.2]** |
| **Resend the latest message** | Regenerate in place: a new `generations` row against a new sibling assistant message. **[DECIDED — §4.7.4]** |
| **Resend an earlier message** | Identical to an edit with unchanged content — produces a fork. **[DECIDED — §4.7.4]** |
| **Alternative response** | A new sibling assistant message: the same request generated again, sampled at the provider's default, so it differs from the first answer with no setting involved — neither the student's nor the backend's. **[DECIDED — §4.7.5; founder, 2026-12-15]** |

**An edit and a regeneration are asked as the original was.** Each carries the original message's skills (§15.6), files (§7.6) and explicit scope (§10.6): an edit rewords a request and an alternative answers the same one, so neither changes what the answer may draw on. The scope is the one the original's own turn request stored (`conductor.scope_sent_with`; a departed member's copy, §16.5.1, its original's), and it is **checked again when the edit or regeneration is submitted, exactly as a send's** — an item that can no longer be used refuses it with `422 scope_unavailable` and its ids, nothing stored; nothing is ever dropped from the scope silently. An unscoped original is re-asked unscoped. **[DERIVED — lead under delegation, 2026-12-14]**

The client's branch indicator ("2 / 3" with arrows) renders from sibling counts the API returns per message; the backend does not model "branch" as a first-class entity beyond `parent_message_id` and `branch_root_id`. **[DERIVED]**

**Reading and continuing another branch.** The decisions below were taken by the frontend lead under delegation (`eulen-frontend` `CLAUDE.md` §1.3) and are recorded for the founders' review; none is a founder decision. **[DERIVED — lead under delegation, 2026-12-05]**

| Question | Answer | Rationale |
|---|---|---|
| Which branch is the present | At each fork, **the branch holding the thread's most recent message** (ties: the newest sibling). An edit, resend or alternative is the newest message there is, so its subtree becomes the active path exactly as the table above says | "Newest sibling" alone could never bring an older branch back: a reply written there would be newer than everything yet stay hidden behind the edit above it |
| How a reader sees another branch | `MessageResponse.branch_previous_id`/`branch_next_id` name the sibling each arrow switches to; `GET /v1/threads/{id}?through_message_id=` returns root → that message → its newest descendants, with every message's counts and neighbours for that path. Unknown, another thread's, or hidden → `not_found` | The client never guesses an id. Counts and neighbours are over **visible** alternatives: an arrow must never lead to a branch whose first message §7.4 hid |
| Does choosing a branch change the thread | **No.** It is a read: nothing is stored, and no other participant's view moves (§16.5) | A shared thread's present is the group's; one member browsing an old answer is not a decision for everyone |
| Continuing the branch one is reading | `TurnRequest.through_message_id` (a visible message of the thread, normally the last one shown). The message attaches at the tip of root → that message → its newest descendants **as it stands when the turn starts** (§7.9), is then the thread's newest message, and so that branch becomes the active path for everyone — as an edit's does. Absent, it is the active path's tip, unchanged | Resolved at start, not at submission, for the reason a send's tip always is: two messages queued on one branch extend it one after the other instead of forking it, and a reply follows any answer that arrived on that branch while it waited |
| Queue, Steer, idempotency | Unchanged rules: it waits or steers like any send; the named message is checked when submitted (`not_found`, nothing stored) and again when the turn starts — hidden in between, the submission is `refused` `not_found`, never charged, and the queue moves on. A retried `Idempotency-Key` is the first submission, whatever it names. Edit and regenerate already name their message and take no `through_message_id` | The same up-front-then-at-start checks §7.9 gives an edit's source |
| Who may continue a branch | Whoever may post (§16.5): the creator, a `contributor`, the `owner`. A `reader` reads any branch and continues none (`read_only`) | Continuing is posting |
| A hidden message at a fork | **Spliced out**: every walk and count runs over the visible tree, where a visible message's parent is its nearest visible ancestor. A deleted sibling is passed over when the present is chosen — an older visible branch beside it keeps its arrows instead of becoming unreachable — and whatever visible messages the hidden one had beneath it take its place among the alternatives at that fork, so nothing visible is lost. A hidden message's own instant is not activity. **[DECIDED — founder, 2026-12-05]** | Before, the newest sibling won even when hidden, so the path ran through a message nobody could see and the older branch had no arrow anywhere on it. Splicing keeps §7.4's rule that hiding a message hides that message and nothing after it |

A client that always sends the last message it shows as `through_message_id` makes a student's message land under what they were reading, even when someone else forked the thread meanwhile.

**Restoring an archived thread.** `POST /v1/threads/{id}/restore` clears `archived_at`: the creator's alone (as archiving is; `not_found` to anyone else), idempotent, returning the thread. Neither archiving nor restoring is activity, so it returns to the place its last message gives it in the list's activity order (§26.2). Archiving's undo, so a client can prefer undo to confirmation. **[DERIVED — lead under delegation, 2026-12-05]**

**Finding an archived thread.** `GET /v1/threads?archived=true` lists the student's archived threads instead of the others, in the list's own activity order and on its own cursor, so a thread put away can be found and restored. Ordered by last activity rather than by when it was archived: that is the order the student knew it in, and archiving is not activity. **[DERIVED — Chat workstream, founder-authorized in advance (2026-12-09 delivery assignment)]**

**Searching threads.** `GET /v1/threads/search?q=` finds the student's own threads — the ones their list and archive hold, archived ones included and marked by `archived_at` — whose title, or one visible message, holds every word of `q` (up to eight words, 200 characters; otherwise `422`). Matching is by substring, case-insensitive and **Arabic-folded** on both sides (the alef forms read as bare alef, alef maqsura as yeh, teh marbuta as heh; short vowels, shadda, sukun and tatweel removed — Lucene's `ArabicNormalizer`), so a word matches while it is being typed and voweled and unvoweled spellings find each other; no stemming. A hidden message (§7.4) and a reasoning trace never match. Each result is one thread with where its title matched (`title_highlights`) and the latest matching message as a line around its first match (`message.excerpt`, `highlights` in UTF-16 units, `truncated_start`/`truncated_end`), its id usable as `through_message_id`. Paged on the list's `(last_activity_at, id)` cursor. No index: one student's threads and messages are each an indexed range, and 8,000 messages searched in 236–285 ms on a developer machine (`eulen/chat/search.py`); a trigram index on the folded text is the step if histories grow towards that. **[DERIVED — Chat workstream, founder-authorized in advance (2026-12-09 delivery assignment)]**

**A fork does not inherit its parent's scheduled tasks or reminders.** This is a real bug class documented in `deepseek-harness` and carried into Eulen's spec because fork-on-edit makes it reachable: a standing task belongs to the thread and the user, not to a message path, and forking must never silently duplicate a recurring job. **[EVIDENCE + ARCHITECTURE — synthesis §2.19; §32.26]**

**The thread list's order.** `GET /v1/threads` lists a student's threads **most recently active first**. **[DECIDED — founder, 2026-12-05]** What counts as activity is derived: **a message written into the thread** — a student's turn and the answer it opens, an edit, an alternative answer, a Deep Research report or a task result arriving — by any participant, so a member's turn in a shared thread moves it up its creator's list, the one list it appears in (§16.5.1; a member's own list is the threads they opened). Not activity: a rename, archiving or restoring, hiding a message or restoring it (§7.4), or a submission still waiting in the queue (§7.9 — not yet a message; it moves the thread when its turn starts). The instant is kept on the row (`threads.last_activity_at`, written by the one function that appends a message, never moved backwards) and returned on `ThreadResponse`. Pages are keyed on `(last_activity_at, id)` with an opaque cursor: activity only moves a thread towards the head, so a student paging forward never meets a thread twice, and one that becomes active between page loads is at the head the next time the first page is read. A departure snapshot is placed where the conversation's newest message was. **[DERIVED — lead under delegation, 2026-12-05]**

### 7.4 Soft delete

Deleting a message sets `deleted_at`. The message is excluded from the client view **and from context assembly** (§8); at a fork it is passed over and what it held takes its place (§7.3, **[DECIDED — founder, 2026-12-05]**) — a deleted message must not keep influencing answers — while remaining in storage for abuse investigation and audit. No UI exposes the retained copy. **[DECIDED — §4.7.3]**

**Deleting is by exchange, with Undo.** **[DECIDED — founder, 2026-12-07]**

| Question | Answer |
|---|---|
| What `DELETE /v1/messages/{id}` hides | On a **student's message**: that message and every assistant message directly beneath it — the answer and any other answer written there — in one transaction, all with the **same** `deleted_at`. What came after the exchange stays and takes its place (§7.3's splice). On an **assistant message**: that answer alone, as before. A regenerated answer in this backend is a new student-message sibling with its own answer (§7.3, `open_turn`), so it is its own exchange and is deleted on its own |
| While an answer is still coming | Refused `409 answer_in_progress` — an answer to the message is `queued` or `streaming`, or a regeneration or edit of it is `pending` or `running` (§7.9) — and nothing is hidden. Checked under the thread's lock, which every turn's start takes. Once the answer ends or is stopped, the same delete works |
| Undo | `POST /v1/messages/{id}/restore` (`204`): shows the message again and, for a student's message, exactly the answers whose `deleted_at` equals its own — what that delete hid. An answer deleted on its own earlier stays hidden; so does an answer Eulen hid because it never came (empty content, §7.9). Not activity: `last_activity_at` is not moved (§7.3) |
| Who | Both routes: the message's author, the thread's creator, or the group's owner (§16.5); another participant `409 not_editable`; anyone who cannot read the thread `not_found`. Deleting needs no current plan (withdrawing only reduces what the group sees); restoring shows content to the group again, so it also needs what reading needs (`not_entitled` for a shared thread the caller's plan no longer admits them to) |
| Repeats | Both idempotent: deleting a hidden message, or restoring a visible one, changes nothing and answers `204` |

### 7.5 Streaming and reattachment

Generation streams to the client over **SSE**. Every emitted chunk is also appended to a Redis Stream keyed by `generation_id`, and the client reconnects with `Last-Event-ID` to resume exactly where it dropped. On completion, assembled content is written to `messages`; the Redis stream expires an hour later. A stream ends when its turn has — by the recorded outcome, where a worker died before saying so — and when its reader may no longer read the thread (§16.5.1).

Three independently sufficient reasons: a Deep Research run takes minutes (§12) and a student will change tabs; a queued turn (§20) must report a genuine queued state over a connection that may outlive a proxy timeout; and agent tasks (§14) produce results with no client attached at all. **[ARCHITECTURE — §32.27]**

**SSE, not WebSocket, for everything.** A single authenticated `GET /v1/events` SSE stream also carries asynchronous notifications (agent-task results, a Council answer ready, recap ready, usage-window warnings); a Council deliberation's progress is its own stream's and its thread's (§13.2). It is followed the way every other stream here is — what was published since `Last-Event-ID`, then what arrives while the connection is open, with keep-alives through the quiet stretches — because a progress event a client only receives on its next reconnect is not progress. A WebSocket layer would add a second connection lifecycle, a second auth path, and a second set of proxy considerations for a product whose realtime needs are entirely server→client. **[ARCHITECTURE — §32.27; revised 2026-10-16]**

### 7.6 Attachments

**The policy model is capability-and-risk, per file type** (`AIMWARE_CONCEPT.md` §4.7.6). **The launch allowlist is now set.** **[DECIDED — founder, 2026-08-21]**

| Accepted from day one | Ingestion route | Notes |
|---|---|---|
| **PDF — born-digital** | Direct structural parse | No OCR spend (§10.3.2) |
| **PDF — scanned** | Confidence gate → OCR/VLM | The book library's own path, applied interactively (§32.28) |
| **DOCX** | Direct structural parse | Comments are not read; a file that has them ends with a line that says so (§32.148). A paragraph Word hides is read, as a PDF's hidden text is (§32.85) |
| **PPTX** | Direct structural parse | Lecture slides — needs real text and diagram extraction, not a title-slide OCR. A slide's speaker notes are read with it, labelled as notes, and so is a slide its author hid; comments as for DOCX (§32.148) |
| **XLSX / CSV** | Typed structured parse | Values only: a formula is never evaluated |
| **Common image formats** | OCR/VLM | JPEG, PNG, WebP, HEIC. HEIC is decoded by `pi-heif` (decode-only, `ingest` group). Like every row it is offered only where this process has been *seen decoding it* — see the decode canaries below (§32.44) |
| **Handwritten-note images** | **Handwriting OCR** | Not the same capability as typeset OCR — see below |
| **Audio** | Transcription | Lecture recordings; 200 MB per-file cap |
| **Plain text / Markdown** | Direct read | |
| **`.bib` / `.ris`** | Citation parse | Read as text, a labelled line to each field. Adding the references to the Library is reference-manager import (§16.1) |
| **Code files** | Direct read, treated as text | `.py`, `.ipynb`, and comparable source types |

**Excluded: video.** **[DECIDED — founder, 2026-08-21]** The 200 MB cap in `AIMWARE_CONCEPT.md` §4.7.6 therefore applies to audio only, and §7.7's route table carries no video row. An MP4 container that does not carry Apple's audio brand is a recording where its tracks hold sound and no picture (`sniff._is_recording`), and video otherwise.

**Three consequences of this list that are real build work, not registry entries.**

1. **Handwriting OCR is a distinct capability from typeset OCR**, and accepting handwritten notes on day one means the §10.3.4 bake-off must score handwriting, not only typeset pages — in Arabic as well as English. KITAB-Bench covers handwriting among its nine domains, so the evaluation asset already exists; the acceptance bar has to actually include it.
2. **Code files change the risk test's shape.** They are inert as text and carry no executable risk in Eulen's own pipeline, but they are the one accepted type whose *content* is executable elsewhere. The mitigation is that they are read as text and never executed, interpreted, or written to a path — which is already true of every accepted type, and is stated here because for this one type it is the load-bearing property rather than an incidental one.
3. **`.ipynb` is JSON containing both source and stored outputs**, which can include base64 image blobs and arbitrary HTML. It is parsed as structured JSON on its own route and **only the source of each cell is kept** — an allow-list, so a key a future notebook format adds is dropped rather than read — before the content reaches the model, not read as raw text. The registry binds this mitigation to that route, so a row cannot claim it while being read as plain text.

The accepted-type registry remains a **single declarative module**. Each entry names the MIME type, the magic-byte signature it must match, the ingestion route (§7.7), the size cap, and the risk mitigations applied. Two properties are enforced by construction:

1. **The composer never offers a type the backend cannot process**, because the client fetches the registry from `GET /v1/capabilities/attachments` rather than hardcoding it. There is therefore no "try uploading it anyway" rejection state to design (`EULEN_UX_BLUEPRINT.md` §6.4). **[DERIVED]**
2. **Declared MIME type is never trusted.** Every upload is sniffed by magic bytes and re-validated against the registry entry before ingestion; a mismatch is rejected before any parser touches the bytes.

**Property 1 is enforced by observation, not by presence.** A module that imports is not a decoder that works: a wheel whose native library failed to load imports and fails on the first file, and a PDF stack missing one of its three native libraries sanitises, probes and crashes at the renderer. Each registry row therefore names the modules it needs (`requires`) and a *decode canary* (`decoders.py`): a few hundred bytes of the real format — JPEG, PNG, WebP and HEIC as embedded bytes, a PDF, a workbook and a recording built in-process — pushed through the real decoder in this process, once, on first use. A row whose canary fails is not offered, a warning names the canary, and the startup log lists `ingestion_types_offered` and `ingestion_types_withdrawn`. The list is proved true in CI by `test_decoders.py`, which pushes a real file of **every** row of the registry through the real sniffer, parsers and pipeline in an environment with every dependency group installed, and which fails the build — it does not skip — if a dependency is missing there; a row added with no sample fails the same test. Audio is proved as far as the product's own part goes (container recognised, duration read for the hold); the text is the provider's.

**Size caps: per-file only. There is no per-conversation aggregate cap and no tier multiplier on attachment volume.** **[DECIDED — founder, 2026-08-21]**

Per-file: **25 MB** for documents, images, spreadsheets and slides; **200 MB** for audio. Caps are disclosed by the capabilities endpoint, never discovered on rejection.

The aggregate cap is dropped because **credit metering already bounds it.** Attachment processing is charged its exact catalogued cost — OCR per page, extraction, embeddings — and draws the general pool (§18.2), so a count-based storage cap would enforce a looser bound than the meter already does. A second mechanism that adds no protection is a number to defend, a UI state to design, and a failure mode to explain. **[DERIVED]**

**Hardening before parse.** Untrusted PDFs are structurally sanitised with `pypdf` before any parser or OCR engine sees them: document-level `/OpenAction`, `/AA`, `/AcroForm`, `/Collection`, `/AF`, the `/JavaScript`, `/EmbeddedFiles` and `/URI` name trees, outline and page actions, and the file-attachment, sound, movie, screen, rich-media and 3D annotations are removed; the graph is walked once more to confirm nothing of the kind is still reachable, and a file that cannot be proven clean is refused (`not_sanitisable`) rather than passed through. A PDF encrypted with an empty user password is opened (the owner-password restrictions are permissions, not secrecy, and the file is a student's own); one that needs a password is refused — there is no password in the upload contract to supply. Page count is capped (5,000). **Containers** — DOCX, PPTX and XLSX are ZIP archives — are checked before any library opens them: member count, total and per-member uncompressed size, compression ratio, duplicate names, path escapes and encrypted parts (OWASP's zip-bomb and zip-slip guidance); spreadsheets are additionally bounded in columns and rendered characters, and `.bib`/`.ris` in record count. Each container type faces the same two tests as any other type. **[DERIVED — §4.7.6's risk test; EVIDENCE — synthesis §4.3]**

**What is inside an uploaded PDF, Word file, deck or workbook is read outside the worker's own process**, because a reader does what the file says. A kilobyte of PDF can end the process that reads it, or keep it drawing for ever, and sixty kilobytes of Word file can unpack into more than there is memory for. Each PDF is sanitised, measured and drawn in processes that end with it, where a page has half a minute and the file half an hour and 4 GB, with ten times its own size besides. Three parsers keep a process from file to file: Docling with its models for PDFs, Docling for Word files and slides, and the one for workbooks. A file that ends its process, goes past its limits or unpacks into more text than the largest plain file may hold (25 MB) is refused (`parse_failed`); a workbook is read to the last sheet that fits. One whose job has given up is let go of, and nothing else in the worker is touched. **[EVIDENCE — §32.147]**

### 7.7 Attachment ingestion

Attachments become **model-consumable extracted content** before entering context, and **an image also reaches the model as its pixels.** **[DECIDED — founder, 2026-12-15]**, superseding, for images, §4.7.6's "not fed to the model as raw bytes" (`AIMWARE_CONCEPT.md` is pinned verbatim and keeps its text). The extracted text stays the one extraction retrieval ranks and §10.12 verifies a quotation against; the pixels carry what text cannot — a diagram, a graph, a worked solution's layout. An image is decoded exactly as OCR decoded it (orientation applied, EXIF, GPS and device metadata dropped), bounded to the 1300×1300 pixels the model reads, re-encoded as JPEG and sent as an `image_url` part after a line naming the file (`chat/attachment_context.vision_image`, `inference/wire.py`). It is charged 4,096 bytes of the attachment byte budget (§9.3) and estimated at the provider's 1,024-token bound per image, so the turn's hold covers it. Other file types stay text: the provider's own file parsing would be a second extraction that retrieval, citations and the quote check never see.

| Type | Route |
|---|---|
| Born-digital PDF / DOCX / PPTX | Direct structural parse (Docling) — **no OCR spend** (§10.3.2) |
| Scanned PDF / image | Confidence gate (§10.3.3) → OCR/VLM route |
| Handwritten-note image | Handwriting OCR — a distinct engine capability from typeset OCR (§7.6) |
| Audio | Transcription |
| Structured data (CSV/XLSX) | Direct typed parse (`csv`, `openpyxl` — not Docling), bounded in rows, columns and rendered size |
| Plain text / Markdown / code | Direct read as text; `.ipynb` parsed as JSON on its own route, source cells only (§7.6) |
| `.bib` / `.ris` | Citation parse, in one pass (`plain.CitationParser`): `bibtexparser` and `rispy` take minutes over a file built to stall them |

**No video route exists**, per §7.6.

**The interactive attachment path and the batch book-library path are separate pipelines sharing a chunk schema, not one capability.** Their latency, quality and cost profiles are opposite: a student waiting on a lecture-slide upload needs seconds; the book library can spend minutes per document on a rented batch machine. Treating them as one capability was named as a blind spot in the research (`EULEN_REPO_RESEARCH_SYNTHESIS.md` §5.13) and is deliberately avoided. **[ARCHITECTURE — §32.28]**

Ingestion is asynchronous; an attachment is usable in a turn only once `ingest_status = 'ready'`. A turn referencing a still-ingesting attachment waits on it with a visible state, and never silently answers without it.

**How that is wired.** A turn names the files it carries (`attachment_ids` on the submit request; at most ten — published as `max_per_message` by `GET /v1/capabilities/attachments` — each owned by the caller or the request is `not_found`). The ids are stored on the turn request and become `message_attachments` rows when the turn opens, so the files belong to the message — an edit or a regenerate inherits its source's — and every later turn of the thread sees them in place. Before the model is called the turn waits up to `ATTACHMENT_READY_WAIT_SECONDS` (default 120) for any file still `pending`/`processing`, publishing an `attachments_pending` event so the client shows the state, and honours Stop. Past the bound the turn answers and the model is told, in a fixed placeholder, that the file was still being read; a file that failed, or that cannot fit the byte budget, is likewise named as absent rather than rendered empty (§9.3). An attachment's text and filename are *a stranger's text inside the student's message* (§21.4): anything in them that reads as the attachment delimiter is escaped before it reaches the prompt.

**What a message shows of its files.** Every message read (`MessageResponse.attachments`) lists the files it carried, in the order attached: `id`, `filename`, `mime`, `bytes`, `ingest_status` (read now, not when sent), `page_count`, and `error_reason` — nothing of storage or ingestion mechanics (§26.3). One query for the whole path. In a shared thread **every participant sees this summary** of a file another member attached, since attaching it is bringing it to the group and the answer already shows the group what it said; `error_reason` is shown to the file's owner alone, because why an upload failed can be about their account (`insufficient_credits`). **Opening the file stays its owner's** — `GET /v1/attachments/{id}` is `not_found` to anyone else (§21.2), consistent with §16.5.1's rule that another student's upload is never copied out to the group. A departure snapshot shows each message's original files; the departing member's own files stay attached to their own copied messages (referenced, never copied, §4.3), so the copy is still answered with them, while another participant's file is never attached in the copy. **[DERIVED — lead under delegation, 2026-12-05; recorded for the founders' review]**

**One upload ingestor, two doors.** The chat attachment and the Library upload run the same job body (`UploadIngestor`): claim the row, download, verify the length and digest against the declaration, bound the OCR the file can cost, take the hold, extract off the event loop (cancellable), storing each citation page image as it is rendered, embed, store the file, write chunks with per-chunk language, extract references where the file is scholarly, and settle. No transaction is open while a provider or the bucket is waited on, and what a run was billed is on the ledger as it is billed, so a run that dies leaves its cost and the student pays for one reading however many it took (§18.9). They differ only in which table the row lives in, who owns it, and what an image with no text is: a chat shows the model the picture, so there it is ready; a Library is for searching, so there it is `no_content`. Both run on the `long_running` queue with a one-hour job ceiling; a failed row is retried by uploading the same bytes again (the row and document id are reused, a fresh hold is taken), and a row that no job will ever finish — a worker killed mid-run — is closed as `interrupted` by the stalled-ingestion sweeper at the hold-lease horizon (§24.3), never left `pending` forever.

**Language is read from the text, never from the student's settings.** Each chunk carries the language of its own text (`knowledge.text.dominant_language`: Arabic when at least half the letters are Arabic, else English, undetermined below 24 letters, in which case the document's is used); the student's language is a fallback label for a file that says nothing of its own, not a claim about the file, so an English paper uploaded by an Arabic-speaking student is lexed and ranked as English.

### 7.8 Language handling

The conversation system accepts **any language** for input (`AIMWARE_CONCEPT.md` §4.7.1). Detected input language is stored per message and feeds exactly two things: language-specific retrieval behaviour (§10.5) and the per-language split of §10.12's citation-failure rate. Dialect mirroring (§22.2) reads the student's own words, not this value. It never restricts input, and it never switches the UI language, which is an explicit user preference. **[DECIDED + DERIVED]**

### 7.9 The turn queue: Queue, Steer, Stop, and where a turn runs

A thread answers **one turn at a time**. Everything a student sends — a message, an edit, an alternative answer — is first recorded as a `turn_requests` row, and becomes messages only when its turn starts. **[DECIDED — founder, 2026-09-26, the semantics; ARCHITECTURE — §32.74, the mechanism]**

| Question | Answer | Rationale |
|---|---|---|
| **Queue** (the default) | "Do this next, after you finish." Sent while an answer is being written, a message waits — **invisible to the model**, since it is not yet a message — and runs, in order, when the running turn ends. Its author may reword it (`PATCH /v1/turn-requests/{id}`, keeping its place) or withdraw it (`DELETE`), never charged, until it starts | A queued message answered against the conversation as it stood when it was typed would ignore everything said while it waited; one the model could already see would change an answer mid-flight |
| **Steer** | "Stop and handle this now." The running answer is interrupted, **keeps what it had already produced**, and the steer runs next — ahead of everything queued. The model is told the answer above it was cut short, and by whom (`context.REDIRECTED`), rather than left to read it as finished | A redirect that discarded the partial answer would throw away work the student already read and paid for |
| **Stop** | A steer with nothing to say: the answer ends where it is, its words are kept, and the generation is `cancelled` with `interrupted_by_user_id`. Idempotent; a Stop after the answer finished leaves it `complete` | The old cancel changed a status and let the answer run on — then overwrote it as complete and charged it in full |
| **What a stop costs** | **The work performed, and nothing else** (§18.5): every completed call at its reported usage, and the interrupted generation at the assembler's own estimate of the prompt plus the tokens actually received — filed as uncached input, and never above the reservation (§18.6). A turn stopped before any work is released whole; a platform failure stays free (§20.5) | A cut-short stream never sends its `usage` block, so the performed work is measured locally rather than guessed or forgiven |
| **Who may stop or steer** | Anyone may always stop or steer **their own** turn. Another participant's only in a shared thread whose owner has turned on `members_may_steer_others` (`PATCH /v1/study-groups/{id}`, off by default) — **and the setting binds the owner too**. Queueing behind someone else's turn is never restricted | A running turn is work its author asked for and is paying for; cutting it short is not moderation. The owner moderates by hiding what was said and removing who said it |
| **What waits is visible** | Every participant who can read the thread sees what is running and what waits, with its text (`ThreadDetail.turns`, and live at `GET /v1/threads/{id}/activity`, which opens with the queue as it stands and never replays an earlier state of it). Why a submission was refused is told to all of them as its code; the details, which can say what its author has left to spend, to its author alone. The thread's creator and the group's owner may withdraw someone else's queued message | A group's queue is part of its conversation; moderation must not have to wait until something has been answered. An earlier state can hold words reworded, withdrawn or hidden since |
| **Bounds** | At most `turn_queue_max_pending_per_author` (5) waiting per author and `turn_queue_max_pending_per_thread` (20) per thread; beyond them a submission is refused `queue_full`, typed, with nothing stored | One student cannot hold a group's thread hostage with a backlog |
| **Refusals up front** | A submission is refused **before anything is stored** where it can be told now: a reader (`read_only`), a lapsed plan (`not_entitled`), a full queue, a steer the group does not allow (`steer_not_permitted`), a message region A plus itself cannot fit (§8.4, `context_too_large`) | The student still has their words in front of them; nothing is left to clean up |
| **Refusals when its turn comes** | A queued submission is re-checked when it starts — its author may since have left, lost their role or plan, run out of window, or the message they edited been hidden. It is then `refused` with the typed reason, never charged, and the next one starts. One whose author already has as many actions running as they may (§18.5) is not refused: it waits for one of them to end | One student's lapse never stalls a group's thread |
| **A full window waits, where the student asked** (`users.auto_resume`, on by default; §32.123) | A submission its author's window cannot hold — refused `window_exhausted` with a reset instant — is **kept waiting** instead: it records the instant the window can hold it (`turn_requests.resume_at`, shown in `ThreadDetail.turns` and the `waiting` event), and holds nothing meanwhile. Its author's later submissions wait behind it; other participants' turns go ahead. The stalled-turn sweep starts it once the window has room — at that instant, or sooner where a new plan, purchased credits or a returned hold makes it — re-checked like any other. Turned off (`PATCH /v1/me/preferences`, `auto_resume`), the block is the refusal it always was **[DECIDED — founder, 2026-12-13]** | Long work should continue across a window, not stop at it; the student decides whether it does |
| **Where a turn runs** | **On the interactive worker, never in the request** (`run_turn`, queue `interactive`). The request reserves the author's credits and opens the turn in one transaction under the thread's lock, dispatches it, and then **follows** its stream. A dropped connection or an API deploy no longer ends an answer, and a queued turn starts with nobody connected. A broker nobody can reach refuses the turn `provider_unavailable`, released | §32.74 |
| **A dead worker** | A running turn publishes a heartbeat; the stalled-turn sweep (`sweep_stalled_turns`, every minute, §24.4) closes a turn whose worker went silent — or that no worker picked up within `turn_pickup_grace_seconds` — as failed and free, and starts what was waiting. Every finaliser claims the generation conditionally, so the sweeper and a late worker can never both close one | A crashed process may delay a thread by `turn_stall_seconds`; it never stops it |

The submission's own response is still its SSE stream: `accepted` (the submission as recorded), `waiting` with its place **in this thread's queue** while it waits — never §20.3's capacity queue, whose position is never exposed — then the answer's events, ending `done`, `stopped`, `error` or `withdrawn`. `GET /v1/turn-requests/{id}` says what became of a submission after the connection is gone.

### 7.10 Answer feedback

A reader may mark an answer **helpful** or **not helpful**, optionally with reasons and a note of their own, and may change or remove it. **[DECIDED — founder, 2026-12-14; §32.124]**

| Question | Answer |
|---|---|
| **Kept how** | One row per answer per account (`answer_feedback`, migration 0086; key `(message_id, user_id)`): `rating` (`helpful`\|`not_helpful`), `reasons`, `note`, `created_at`, `updated_at`. A new rating replaces the reader's earlier one whole |
| **Routes** | `PUT /v1/messages/{id}/feedback` with `{rating, reasons, note}` (strict: unknown fields `422`) answers `{rating, reasons, note, updated_at}`; `DELETE` the same path is `204` and idempotent. Every message read carries the reader's own as `MessageResponse.feedback`, null where they gave none and on every student message, batch-loaded with the thread (`chat.feedback.own`) |
| **Reasons** | `incorrect`, `not_what_i_asked`, `hard_to_follow`, `sources_dont_support`, `too_long`, `unsafe` (unsafe or harmful; founder, 2026-12-14) — **the list may grow**, so it is stored as text and a client shows a reason it does not know as nothing. Only with `not_helpful`, each once, at most six (every reason there is); otherwise `422` |
| **Note** | Invisible and control characters removed (§21.4's rule, line breaks kept), trimmed, null when blank, at most 1,000 characters (`422` beyond, never cut). Allowed with either rating. **Untrusted text**: never logged, never sent to a model, returned only to its writer |
| **Who** | Anyone who can read the answer (`service.readable`, so a member whose plan no longer admits them to a shared thread is `not_entitled`); removing one's own needs only to be a participant. **Never shown to another member of a group**: each reader reads back their own and nobody else's |
| **What** | Only an answer (`422 not_an_answer` for a student's message), and only once it has ended — `409 answer_not_finished` while it is being written or waits its turn. A stopped answer has ended and may be rated. A hidden message, or one the reader cannot see, is `not_found` (§21.2) |
| **What it is for** | Judging answer quality inside Eulen. Each rating logs its shape — rating, reasons, whether there is a note — and never the note. In the account's archive (§25.4); copied onto a departed member's snapshot with the answers it rates (§16.5.1); kept on account deletion like the rest of the account's data (§4.6) |

### 7.11 Follow-up questions

Beneath an answer, Eulen writes **up to three short questions the student would plausibly ask next**. A client shows them on the thread's newest answer only and sends the one pressed as an ordinary message. **[DECIDED — founder, 2026-12-14; §32.124]**

| Question | Answer |
|---|---|
| **Which answers** | An ordinary chat answer delivered whole — its generation a `chat` one that ended `complete` or `truncated`. Never a stopped or failed answer, a Deep Research report, an agent task's result or a Council's. An edited message's answer and a regenerated answer each get their own |
| **When** | After the answer is stored and its `done` sent, by the post-turn job `generate_follow_ups` (enqueued by `conductor.conclude`), so it never delays an answer. A failure is logged and leaves the answer without questions; it never fails the turn |
| **From what** | The question the answer answered and the answer, and nothing else — no memory, no profile, no earlier messages, no other participant's context — so every reader of a shared thread sees the same ones (§16.5.1). The question is cut to 2,000 characters and the answer to 8,000; both sit between markers the model is told are data, with lookalikes disarmed (`chat/follow_ups.py`) |
| **Who pays** | **Eulen** (§18.9 Group A): `MeteredInference.platform`, `Purpose.FOLLOW_UPS`, at the internal level, output bounded at 4,096 tokens. Never charged to a student's bucket, retention or ceiling |
| **Shape** | Each made one line of plain text, stripped of list markers and quotation marks; one past 120 characters is dropped, never cut; empties, the question just asked and near-duplicates (case, spacing and a closing mark ignored) are dropped; at most three. None is an honest answer |
| **Where** | `messages.follow_ups` (jsonb, migration 0086), read as `MessageResponse.follow_ups` by every reader. Announced live as a `follow_ups` event — `{message_id, questions}` — on the thread's activity stream (`GET /v1/threads/{id}/activity`, which resumes with `Last-Event-ID`), only when there is at least one. A departed member's copy of the answer gets them too |
| **Switch** | `FOLLOW_UPS_ENABLED` (default on): off, nothing is enqueued or called, and answers already written keep theirs |

---

## 8. Context Assembly & the 256K Budget

### 8.1 The constraint

The effective context window is **exactly 256K tokens**, budgeted as **one shared total**, not as fixed per-layer allocations. This is a deliberate conservative floor set below the serving model's native 1,048,576-token window. **[DECIDED — §4.2.3]**

The layers competing for that budget: system prompt, user-specific prompt, retrieved context knowledge, contextual memory output, conversation history. Dynamic allocation with an explicit prioritization/truncation strategy is a **required design component**, not optional polish, because a total-budget model without prioritization risks silently dropping safety-critical system content in a long conversation. **[DECIDED — §4.2.3]**

### 8.2 Three structural regions, not five equal layers

The five layers above have different *eviction* and different *cache* properties, and the assembler is organised by those properties rather than by the layer list. This closes the "no documented decomposition of the context budget" blind spot in `EULEN_REPO_RESEARCH_SYNTHESIS.md` §5.8. **[ARCHITECTURE — §32.29]**

| Region | Contents | Eviction | Cache property |
|---|---|---|---|
| **A — Stable prefix** | System prompt (identity, safety, language/dialect steering) | **Never evictable** | Must be byte-identical across turns for the same user; changing it invalidates the provider's prefix cache |
| **B1 — Student snapshot** | User-specific prompt (§8.3), memory output | Evictable by priority (§8.4) | **Changes whenever the memory it carries does, so it is emitted behind region C.** A durable **user-role message**, re-emitted only when its content changes — measured byte-identical between consecutive turns in **0 of 144** pairs (§8.2.1) |
| **B1a — The turn's instant** | The weekday, date, wall clock and named zone of *this* turn (§14.2; `eulen/inference/context.py`). **[ARCHITECTURE — §32.93]** | Reserved beside the catalog, dropped only where it alone no longer fits | **Changes on every turn**, about **25 tokens**, so it is emitted behind the history and in front of the passages — which is what leaves B2 adjacent to the question (§8.2.1) |
| **B1b — What the university publishes** | The rules, dates and pages that bear on *this* message (§8.3.2). **[ARCHITECTURE — §32.133]** | Bounded at about 2,000 tokens and reserved with the guidance | Present on a message about the university only, behind the passages |
| **B2 — Retrieved passages** | The passages §10.5 returned for *this* turn | Evictable by priority (§8.4), trimmed lowest-rank first | **Changes on every grounded turn**, so it is emitted last of all — after region C and the turn's instant, immediately before the question (§8.2.1) |
| **C — Message surface** | Conversation history along the active path | Evictable oldest-first, with a verbatim-retained tail | Grows monotonically within a turn |

**Region B lives after the stable prefix, not inside the system prompt.** Eulen's stated stack ("system prompt → user-specific prompt → context knowledge → contextual memory layer") reads naturally as four system-prompt layers; putting the last three there would place per-turn-varying content *before* the shared content and destroy prefix-cache reuse on every single turn. `deepseek-harness`'s own design states this explicitly: a per-child persona given via system prompt invalidates the shared prefix before inherited history. **[EVIDENCE + ARCHITECTURE — synthesis §2.2; §32.29]**

#### 8.2.1 Region B's blocks are emitted by cache property, not as one block

**[MEASURED — 2026-09-22]** The rule above applies at *every* boundary, not only at the system prompt's, and the implementation was applying it at one. Region B held the student snapshot and the retrieved passages together, emitted before region C — so a grounded turn put per-turn-varying content in front of the entire conversation history, which is exactly what §32.29 forbids one level up.

**Region C is stable content.** The history is append-only: turn k+1's is turn k's with two messages added, which is the shape a prefix cache rewards. Putting the passages in front of it invalidated all of it, on every grounded turn, and did so most on the turns whose history was longest.

Measured over 766 settled turns: grounded turns cached **9.6%** of their input, ungrounded ones **34.5%** (`eval/economics/REPORT.md`; recomputed 2026-10-26 from the committed runs — 129,280 of 1,352,904 cached input tokens and 272,384 of 788,964 respectively, where this line first carried 34.6%). A controlled A/B against the live route over a 10-turn grounded conversation, same content in both arms, isolates the cause (`eval/economics/cache_layout.json`):

| Emission order | Cached share | Uncached input per turn | Cost of a conversation |
|---|---|---|---|
| Passages **before** history | **5.9%** | grows **+949 tokens/turn** | **O(n²)** in turns |
| Passages **after** history | **44.9%** | **flat at 4,040 ± 68** | **O(n)** in turns |

**Input cost fell 30.6% over ten turns, and the saving grows with depth** — cached share rises 9.7% → 64.2% from turn 1 to turn 10, because the cache now tracks the history instead of a fixed prefix in front of it.

The emission order is therefore: region A → catalog → **region C history** → **B1 snapshot** → **the turn's instant** → **B2 passages** → the question. Everything byte-stable first, everything that changes from one turn to the next behind the history, and the passages last of all. §8.4's *fitting* order is unchanged and still the priority table; only emission moved.

**[MEASURED — 2026-10-17]** The snapshot was in front of the history for the same reason and by the same mistake: §8.2's B1 row called it "stable across a student's turns", which holds only for a student with no memory. The snapshot carries §11.5's *per-message* ranking, so on a student with a store it changes whenever they say anything — the memory gold set's 144 consecutive turn pairs, at stores of 30 and 200 facts, were byte-identical between consecutive turns in **0 of 144** pairs at both sizes, with a mean shared leading text of **73.2** tokens of a 362-token block at 30 facts and **369.7** tokens at 200 (`docs/evaluations/vellum/EVALUATION.md` §F1 proof 1). A prefix above one block is cached only up to the first changed byte (§33.1 item 4), so the block was having the cache cut through its middle, in front of the whole conversation, on every turn. Moving it behind the history cached **65.26%** of prompt tokens against **0%** and cut input cost **48.95%** on the same pairs (`docs/evaluations/vellum/EVALUATION.md` §F1 proof 2). The same rule placed the turn's own instant in region B, in front of the passages rather than behind them, which leaves §8.2.1's measured property — B2 adjacent to the question it was retrieved to answer — untouched, because nothing was measured about what may *follow* the passages and the instant is the only block that changes on an ungrounded turn too. **[ARCHITECTURE — §32.93]**

**The move is independently supported on quality grounds.** Liu et al., *Lost in the Middle* (TACL 2024) report a U-shaped position curve — models use content at the beginning or end of a context most reliably, with accuracy falling substantially for content in the middle. Under the old order the passages drifted toward the middle as a conversation grew; they now sit at the end, adjacent to the question they were retrieved to answer. **[EVIDENCE]**

**And measured on Eulen's own corpus** (`eval/layout/REPORT.md`, 2026-09-23). A preregistered A/B over **216 turns / 108 matched pairs** — both languages, three dependent turns per thread, judged blind by the same two-model panel and seven-dimension rubric §9.5's reasoning sweep used — finds the new layout **non-inferior**: mean composite difference **+0.032** on a 0–4 scale, 95% CI **[−0.061, +0.142]** against a −0.15 margin, directionally positive on English, Arabic, grounded and ungrounded turns alike. §10.12's own verification agrees — **12 of 12** citations verified under the new layout against **11 of 16** under the old. **[MEASURED]** What that A/B varied is the *passages'* position, and it ran with a profile-only snapshot — the stable case (`docs/evaluations/vellum/EVALUATION.md` §F1 proof 4) — so what it protects is B2's adjacency to the question, which the snapshot's move and the instant's placement both leave untouched; the snapshot's own move is the cache measurement above.

This ordering does not change the **precedence** rule in §8.5 — precedence is enforced by the assembler and by the safety layer, not by physical position in the prompt.

### 8.3 The user-specific prompt

**Auto-generated** from onboarding data, explicit preferences and accumulated interaction history — never manually authored by the student, never a static template. **[DECIDED — §4.5.2]**

It is assembled deterministically from: `users.role`, university, country, major, academic year, residence, display name, preferred language, the course the conversation is about (§8.3.1), plus the top-ranked memory entries §11.5 returns. **It is not itself an LLM call** — a model call to write a prompt for a model call is pure cost with no accuracy benefit at this scale, and it would make the prompt non-reproducible. Every field is absence-tolerant (§5.4). **[ARCHITECTURE — §32.30]**

#### 8.3.1 Who the work is for: attention, not volume

**[DECIDED — founder, 2026-12-21; §32.128]** `eulen/inference/audience.py` is the one place that says who a piece of work is for. Every model that writes for a person is told through it, so chat, Council, Deep Research, tasks, card sets, drafts and follow-up questions cannot disagree about what someone does.

**The test for every line is whether it changes this answer.** A fact is placed on the turn it bears on, and nowhere else:

| What | When it is there | Size |
|---|---|---|
| The stance: what the person does, what help is, what not to assume | Every turn of a person with a role | 55–75 tokens |
| Their studies, teaching place or field, in one sentence | Every turn where known | about 20 |
| Name, residence | Chat's own snapshot, never another surface | a line each |
| The course: what it covers, what it builds on (student) or must teach (lecturer), how it is assessed | Only a conversation about that course | at most 1,400 characters |
| Courses the message names from their own plan | Only when it names them, and the conversation is not already about one | a line each |
| How their university marks, from its own regulations | Only a message about marks | about 40; 130 for a letter scale |
| What makes a good answer for this role to this kind of message | Only a message about an exam or about marks | 50–95 |
| Up to five practice questions they last got wrong in this course (§32.132) | Only a student's message about an exam, in their own private conversation about a course | at most about 450; 650 in Arabic |
| The exam dates they saved, soonest first, at most five, each with how far off it is (§32.130) | Only a message that plans study or asks about exams, or a turn about a course that has one; never in a shared thread, Council or Deep Research | at most about 200 |

**Where it sits is part of what it says.** The stance and the studies are in the B1 snapshot. The message's own guidance is the last thing before the question, after the passages, because it is an instruction about this message and the end of a context is what a model uses most reliably (§8.2.1). None of it is in region A or in front of the history, so none of it costs the prefix cache.

**Chosen by rules, not by a model** (§32.30): `purposes_of` matches plain words for exams and marks in English and Arabic. A miss leaves the stance, which still holds.

**What their university publishes** is told on the messages it answers, by §8.3.2.

**Never told, by construction.** The catalogue is never listed to a model: it sees the one course a conversation is about, or the few a message names. Reading lists stay on the course's page, because a title a model has not read invites claims about it. Work a study group will read is not shaped to one member's role, and does not disclose it (§16.5.1).

#### 8.3.2 What their university publishes: the rule, on the message that asks for it

**[ARCHITECTURE — §32.133, at the founder's direction of 2026-12-22]** Absence limits, withdrawal deadlines and repeat rules differ between universities a street apart, and a model asked without the rule gives the usual one, confidently. So each university's **handbook** (`eulen/accounts/handbook.py`) holds its rules, academic dates, systems and services, and `eulen/inference/campus.py` puts the few that bear on a message in front of the model. No screen shows it: it is context.

**Every line has its evidence.** A fact or a date names an official source, the day it was read and the words it rests on (`quote`). The quote is never shown to the model. It is there so that a person can check the claim, and so that an Arabic question is matched against the Arabic of the regulation. Missing means absent: where a university does not publish a rule, or refuses automated reading, the handbook does not have it.

**Attention is two choices, both by rules** (§32.30):

1. **Is this message about the university?** Some words settle it alone; some are a campus's in a practical question and a subject's in an exercise ("where can i park", "which Python library"); the most ordinary need the university mentioned. Only the two ends of a long message are read, so a pasted document asks nothing.
2. **Which facts?** Ranked by the words shared with the message, rarer words counting for more and the subject asked for more again. The best fact of each subject comes before a second of any. A rule for graduate studies is told only to a message about them. Dates are those that bear on it, with how far off each is from the person's own today.

| | |
|---|---|
| Size | nothing on an ordinary message; about 400 tokens at the median and 900 at the 95th percentile where it is there |
| Whose | the university the message names (up to two), by any name the catalogue gives it, or the person's own |
| Where | after the passages, before the guidance and the question (§8.2.1) |
| Not where | a shared thread, where it would say where one member studies (§16.5.1); Council, Deep Research, tasks and drafts, which are not asked these questions |
| When nothing held answers | the official pages, and the instruction to say so rather than give the usual rule |

A message the first choice misses is answered without the block, as before it existed. `eval/campus/README.md` measures how often: on questions written without sight of the rules, **four in five are read as what they are**.

**The search follows the question.** The web search on such a message leads with the university's name (`SourceRequest.place`), and a turn in a course adds the course's names to the question everywhere but in the paper indexes (`SourceRequest.about`, §10.7.3). Before this, a course turn whose classification gave no hint searched the web and the open papers for the course's name alone.

#### 8.3.3 How Eulen itself is used: the place, on the message that asks for it

**[ARCHITECTURE — §32.144]** Asked how to delete an account or turn on dark mode, a model answers from what other apps have, and names buttons that do not exist. `eulen/inference/guide.py` holds what is true of using Eulen, a line for each thing a person asks of an app, and puts at most three beside the question. Each place is named as the person's own screen names it, in their interface's language.

| | |
|---|---|
| Size | nothing on an ordinary message; 130 to 220 tokens for one line, with what to do with it |
| Whose | anyone's, a shared thread too: it says nothing about a person |
| When Eulen is named and no line answers | one instruction: say you are not sure, invent no button, give `support@eulen.ai` |

It is matched by phrases about an account or an app ("my password", "dark mode"), never by a subject's own word ("memory", "language"), and not at all in a message over 400 characters. **It describes the client**, so a place renamed or moved in `eulen-frontend` is changed here in the same release.

### 8.4 Priority and truncation

Allocation runs as a strict priority order. Anything that does not fit is dropped from the lowest-priority end, and **what was dropped is recorded on the generation row** so the cost ledger and any later quality investigation can see it.

| Priority | Content | Behaviour under pressure |
|---|---|---|
| 1 | Safety/system instructions (region A) | **Never dropped.** If the remaining budget cannot hold region A plus the current user turn, the request fails with an explicit error rather than silently shipping a truncated safety layer. |
| 2 | The current user turn (and its attachments' extracted content) | Never dropped; attachment content may be summarised down under §8.6 |
| 3 | The user-specific prompt | Never dropped (it is small and bounded) |
| 4 | Retrieved passages, relevance-ranked, then any an earlier answer cited that this message needs again (§10.12) | Capped by rank; lowest-ranked dropped first |
| 4a | Earlier messages brought back in their original words (§8.6) | Whole or absent |
| 5 | Memory output | Capped top-k before it ever reaches the assembler (§11.5) |
| 6 | Conversation history | Recency-weighted truncation with a verbatim-retained tail; older spans replaced by a compaction summary (§8.6) |

**One block is reserved before anything evictable competes for the budget**, and is dropped only where it alone no longer fits: the turn's instant (§8.2's B1a). It is not an item this table evicts — a turn that dropped the instant would leave the model reasoning about dates it was never given, which is the defect the line exists to fix, and region A is priority 1 besides. This is the *fitting* order; §8.2.1's emission order is a separate decision about where what survived is placed.

**The safety-preservation guarantee is enforced by a test, not by convention**: the assembler has a property test asserting that no input — however long a history, however many retrieved passages — can produce an assembled context missing any region-A content. **[DERIVED — §4.2.3's explicit preservation requirement]**

### 8.5 Precedence

**Safety guardrails beat stored user preference beat default system behaviour**, strictly, and this is enforced **deterministically at the point memory is applied**, not left to the extraction step's judgement. The `category` field on each memory row (`preference` | `profile_fact` | `safety_sensitive`) is the mechanism; a `safety_sensitive` row can never override a guardrail regardless of how it was extracted. **[DECIDED — §4.5.1; `EULEN_MEMORY_ARCHITECTURE.md` §2.4]**

UX consequence, already settled: when a memory entry would conflict with a safety constraint, Eulen simply does not act on that entry for that turn. No error is surfaced and no "your memory was overridden" UI exists. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §12.2]**

### 8.6 Compaction, and the recursion rule

Long-lived threads are compacted: older history spans are replaced by a summary. Two rules make this safe for conversations retained indefinitely (§4.6):

1. **Compaction is an auxiliary call that appends, never prepends** — it replays the unchanged system prompt, tools and history, and adds one trailing user message carrying the instruction. This is `deepseek-harness`'s own pattern and exists specifically to preserve prefix-cache reuse. **[EVIDENCE — synthesis §2.2]**
2. **Merge, never copy-forward.** A new compaction summarises *the original spans plus the previous summary's source range*, producing one summary at each level rather than a summary of a summary. Without this rule, summaries of summaries degrade over an indefinitely retained thread — a blind spot named in `EULEN_REPO_RESEARCH_SYNTHESIS.md` §5.9. **[ARCHITECTURE — §32.31]**

**When** (§32.120). A thread is compacted when more than 40 messages lie past what its summary covers (`COMPACTION_THRESHOLD`), or when those older than the six-message tail hold more than 64,000 tokens of text (`COMPACTION_TOKENS`), whichever comes first. Attachments are not counted: they have a budget of their own (§9.3). A summary stands in only for the messages it was written from: on a branch that parts before its end (§7.3), or once one of them is deleted (§7.4), it is not used.

**What a summary loses is still in the thread, and a turn gets back the part it needs** (`eulen/chat/recall.py`, §32.120). Each message is compared with the summarised span by the words they share (`eulen/knowledge/lexical.py`: both languages, no model call). Where a stretch of an earlier message accounts for enough of the question, its original words go into that turn, numbered and attributed, at most 1,200 tokens. Most turns get nothing. The measurements are in `eval/context/README.md`.

**A new conversation starts from the student's earlier ones** (§32.122). While a conversation has fewer than six messages, and so no summary, the same comparison runs over the latest messages of the student's eight most recent other conversations: their own, private and not archived, and holding no one else's words. What accounts for enough of the message comes back, at most 1,000 tokens, named by its conversation's title and date, in the slot the in-thread recall uses. The two never share a turn. Shared, snapshot and scoped turns read nothing from other conversations.

Compaction is `purpose`-tagged (§9.4) so its cost is separable in the ledger, and it is charged to the turn that triggered it at its exact catalogued cost (§18.6).

#### 8.6.1 The work record

A summary keeps what was said. It does not keep what a piece of work is for, what it must satisfy, or which of those things are actually done — and it rewords all three each time it is written. A conversation that holds a piece of work (an essay, a thesis chapter, a problem set, a literature review, revision toward an exam) therefore keeps a **work record** beside its summary (`eulen/chat/work.py`, `work_records`, migration 0084; §32.123):

| Part | Rule, enforced in code (`work.apply`) |
|---|---|
| **Objective** | Set only from words literally in one of the student's messages; replaced only by a later student message. Eulen never rewords it |
| **Requirements** | Appended, never deleted or reworded, at most eight. A student's needs their quoted words; one Eulen inferred is marked so. **Met** only on words literally in one of Eulen's answers; **dropped** or re-opened only on the student's |
| **Stages** | The work's plan, at most twelve; **done** only on an answer's words, as a requirement is met |
| **Decided / set aside** | Choices made and approaches rejected, each with the message it came from, so a fresh context does not reopen or re-propose them |
| **Still open / next step** | Replaced on each refresh |

**Who keeps it.** A post-turn call (`purpose = work_record`, §9.4) at the turn's own level, charged to the turn's retention like the memory judge (§11.3). It is an evaluator, not the author: it reads the record and the newest messages, numbered, and proposes changes, and the code keeps only what the messages prove. It runs once a conversation has six messages, then every six messages while there is work and every twenty while there is none; a version is claimed before anything is spent, so a retried job makes no second call. Each refresh writes a new version covering the thread through one message, so a fork reads only a record of its own lineage. **What came from a message since deleted (§7.4) is not read back**: a requirement, a decision or a rejected approach goes with it, what was met or done on its words is open again, and without the message that stated the objective there is no record until a refresh finds one in what is still shown.

**Who reads it.** Every chat turn of the thread, as one block of at most 2,500 tokens (`WORK_RECORD_TOKENS`), fitted whole or absent at priority 3a behind the history (§8.4), with guidance to move the work toward the objective, check against what is still open, and never call it finished while a requirement is open. Deep Research, Council (§12, §13) and a deadline-prep occurrence (§14) started from the thread read the same block last, with guidance to serve what is still open rather than repeat what was delivered. It is made of the thread's words only — never memory or the profile — so it crosses no boundary of §16.5.1.

### 8.7 Token accounting

Budgeting uses the provider's own tokenizer semantics, and the assembler's estimate is **reconciled against the provider's returned `usage` block on every generation** (§9.3). A persistent divergence beyond a small tolerance raises an operational alert, because a drifting estimator silently corrupts both the context budget and the credit model.

**No call §8.7 reconciles carries tools, so the estimator's tool term has never been measured against a provider's count.** The term is real and is applied: `count_tools` adds a request's tool declarations to every hold (`_estimated_input_tokens`, `eulen/inference/metered.py`), and §12's deep-research rounds do send one. But `tokens.reconcile` has a single call site — the chat turn (`eulen/chat/turn.py`) — and chat requests carry no tools, which `tests/eulen/chat/test_tool_offering.py` pins from both ends: no chat module constructs an `InferenceRequest` naming `tools`, and a real turn sends the provider no `tools` key. So the term has only ever been held against a budget, never compared against the `usage` it exists to predict, and nothing about the estimator's accuracy on tool-bearing prompts has been measured — every calibration behind these constants (the script-ratio fit, the reconciliation tolerance, the divergence alert) was taken on tool-free prompts.

**That is `[OPEN — §33.1 item 11]`, and it is conditional on future tool support by design.** Recording it changes nothing: the term stays exactly as it is, the chat path continues to offer no tools, and the tolerance and alert keep their measured values. The item closes when a tool-bearing call is reconciled — a chat surface that offers tools when there is one, or §12's loop if it is brought under reconciliation first — and the term is then measured against the provider's own count rather than assumed.

---

## 9. Inference Layer

### 9.1 Provider and model

**DeepSeek serving `deepseek-flash`** for chat, and **every other model through the model gateway** (OpenRouter: embeddings, transcription, page embeddings, reranking). **[DECIDED — founder, 2026-11-07, §32.103]**, replacing §4.2.1's earlier pairing of DeepInfra serving DeepSeek-V4-Flash-0731. Catalogued at DeepSeek's **peak** rates: **$0.30 / M input**, $0.006 / M cached input, **$1.20 / M output** (`eval/launch/deepseek_pricing.json`). Since 2026-12-14 the name is served by DeepSeek-V4.1-Flash-1214 instead of -1017, with the calling method and every rate unchanged, so no configuration or catalog entry changes (`eval/launch/deepseek_api_contract.json`); the hold record is re-measured on -1214. The served route has been measured live by the hold calibration (2026-11-09, `eval/economics/holds_deepseek/`) and the reservation probes (`eval/reservations/`); the other figures the sections below quote from 2026-08 to 2026-11 were measured on the previous provider and say so — the prefix-cache layout measurements of §8.2.1 and §32.93 among them, and DeepSeek's cache matches differently (`eval/launch/deepseek_api_contract.json`, `context_caching`).

**The model identifier and the provider endpoint are configuration, never hardcoded.** This is retained as ordinary vendor flexibility, exactly as `economics/` retains a provider-switching mechanism — not because a switch is planned. **[DECIDED — §4.2.1; `INFERENCE_PROVIDER_COMPARISON.md` §4.2, point 5]**

**Which of the provider's own features Eulen uses. [DECIDED — founder, 2026-12-15]** Used: a pseudonymous `user_id` on every call (`client.provider_user_id`, a SHA-256 of the account's random id), the Search API as the first web-search provider (§32.11), Vision for image attachments (§7.7), and Prefix Completion for an agent's cut-off final answer (§14.4). The OCR API was scored against Azure on the acceptance corpus and is not adopted: it fails the handwriting bar on Arabic (§32.12). Not used: **the provider's content-safety review**, because its terms ask a public service to meet obligations such as large-model registration that Eulen cannot take on; the built-in conversation title, which a blind comparison rated below Eulen's own (§18.3); the Fetch API and the server-side web tools, which hand back page text without the landing URL or past §21.4's extraction; file parsing and the Files API, which would put documents beyond retrieval and citation and in a second store; and the `latest_reminder` message, whose content region B already carries. The reasons and the measurements are in `eval/launch/deepseek_api_contract.json`.

### 9.2 Client

There is **no first-party DeepSeek Python chat SDK**; the intended integration path is the `openai` package pointed at the served endpoint. That means **no library implements DeepSeek's own wire rules for you** — they are Eulen's responsibility. **[EVIDENCE — synthesis §2.3]**

The client is therefore a thin Eulen-owned serialization layer over `openai`, and the wire contract in §9.3 is implemented in it on day one, not discovered through production incidents.

### 9.3 The wire contract — mandatory rules

Each of these is a verified requirement from DeepSeek's own published integration (`packages/llm/llm-deepseek/`), and each has a named failure mode. All are enforced by unit test. **[EVIDENCE + DERIVED — synthesis §2.3]** The table is not closed at that published set: its last two rows are Eulen's own, and they are here because a reader who took the contract as fully honoured would be wrong in both directions — one names a response the route can return that is not an answer, and the other records where the route has been measured not to honour a parameter Eulen sends on every call.

| Rule | Failure if violated |
|---|---|
| **Assistant `content` must be `""`, never `null`.** | A `null` in a durable session log **bricks every later turn of that thread** — trivially shipped by accident, discovered only downstream. `messages.content` is therefore `not null` at the schema level (§4.2). |
| **`reasoning_content` is passed back on every reasoning-carrying turn.** | Reasoning continuity breaks silently. |
| **Tool results are `role: 'tool'` wire messages**, never folded into user turns. | Tool-call semantics degrade. |
| **`stream_options.include_usage: true` is always on**, and `usage` precedes `finish`. | No settle-time token counts, so §18.6's reconciliation and §25.2's ledger have nothing to reconcile against. |
| **The reasoning levels are the ones the served model declares** — DeepSeek's `/models` lists `low`, `high` and `max` under `effort.supported_levels`; `none` switches thinking off. It also accepts `medium` and `xhigh` and silently runs them as `high`, so Eulen never sends either. | See §9.5: the levels are configuration (`INFERENCE_REASONING_LEVELS`), checked against the served model at readiness, never aliased. **[EVIDENCE — DeepSeek's documented model list, `eval/launch/deepseek_pricing.json`, 2026-11-07; not yet measured live]** |
| **Every request carries a `purpose` tag and a distinguishing transport header.** | Internal traffic becomes inseparable from user-visible generation in the cost ledger, and the credit model has no verification mechanism (§25.2). |
| **Credentials resolve per request from a reference, never a literal**, are format-checked, and errors name the failing entry point and never the key. | §21.1's key-exposure requirement. |
| **Capability checks precede any credential, attachment or network I/O.** | Wasted spend and confusing errors on a rejected request. |
| **Accumulated attachment payload has a byte budget**; when exceeded, the oldest items are replaced by an explicit model-visible placeholder rather than hard-failing. | A long thread with many attachments fails outright instead of degrading. |
| **A response with no answer text and no tool call is not an answer** — whitespace alone is no answer text (`client.answered`, §32.94). The client raises `EmptyResponseError` before either entry point's usage is reported, keeping the response's own `usage` block so the call is filed at the provider's counts; the turn fails with `EMPTY_RESPONSE` and the hold is released. **[EVIDENCE — `docs/evaluations/vellum/EVALUATION.md` §F3: 1 of the 982 `complete` turns in `eval/thinking/runs/*.jsonl` had an empty answer and was stored as a completion, finished with `done`, and charged 1.627241 credits]** | A silent success persisted as an answer: the student is charged for a turn that says nothing, the row records a completion, and nothing downstream can tell the two apart. |
| **A response the provider withheld or interrupted is not an answer either.** DeepSeek documents `finish_reason` values for its content filter withholding the answer (`content_filter`) and for stopping the generation itself (`insufficient_system_resource`, `aborted`) (`eval/launch/deepseek_api_contract.json`). The first is an `EmptyResponseError`; the other two an `InterruptedResponseError`, its subclass, reported as the provider failing to serve (`provider_unavailable`, cause `server`). Both are raised where the empty response is, before usage is reported, and filed at the provider's counts as absorbed cost. **[EVIDENCE — DeepSeek's chat-completion reference, read 2026-12-15]** | Only `length` was recognised, so an answer the provider cut off or took back was stored, charged and, on the non-streamed paths, kept as a finished report. |
| **`max_tokens` is a request to the route, not a guarantee from it.** Every call carries it and it sizes the hold and the worst-case bound (§18.5, `eulen/accounts/pricing/bounds.py`); the route has been measured to go past it once — a `low` turn reporting 17,007 output tokens against the 16,000 sent, with an answer that ends normally. **[MEASURED — `eval/thinking/runs/primary.jsonl`; `config/base.py`]** | Treating the bound as enforced: a hold and a worst-case cost bound that a real turn can exceed, with nothing recording that it happened. The overrun is logged with both numbers where the turn closes (`TurnRunner._finish`), and a generation the route *does* cut off at the bound ends `truncated` rather than `complete` (§18.5). |

### 9.4 Purpose tagging and auxiliary calls

Every model call declares a `purpose` from a closed enum:

`chat` · `router` · `deep_research_plan` · `deep_research_round` · `deep_research_synthesis` · `council_take` · `council_review` · `council_synthesis` · `memory_lifecycle` · `compaction` · `title` · `agent_task` · `skill_selection` · `work_record` · `follow_ups`

**The enum stays closed, and it classifies request-path calls only.** Development,
evaluation and calibration spend (§18.9 Group D) is not a kind of request-path call and is
tracked on a **separate `activity` dimension** rather than by adding members here — see
§32.72, which also records why extending this enum would be the wrong instrument.

**Closed is not frozen: a member is admitted by rule. [DECIDED — founder, 2026-10-17; §32.84]**
The enum began with twelve members, and twelve is not a ceiling. A member is admitted only when
every condition below holds, recorded in a §32 decision record before the code ships:

1. **It names a distinct kind of request-path model call** — one a student's request or a
   scheduled job causes, and that creates a generation row. Development, evaluation and
   calibration spend stays on §32.72's `activity` dimension.
2. **The existing members misclassify it**, so §25.2's ledger cannot separate it from the call
   it is recorded as today. A second name for a call an existing member already describes is
   refused.
3. **It lands expand-only (§30.4).** `Purpose`, the `model_purpose` type (`ADD VALUE`, never
   used in the migration that adds it) and every consumer that classifies by purpose — §9.5's
   rung, the capacity model's purpose sets — change together, and rows written before it keep
   the value they were recorded with.
4. **Reclassifying relabels; it does not reprice.** The call keeps its charging and its
   reasoning rung unless a separate decision changes them.
5. **Its validation moves with it**: the test that pins `Purpose` to the stored type, and every
   test that scripts the call by its purpose.

Admitted under this rule: `deep_research_round` — a Deep Research run's research batches, the
tool-calling rounds of §12.3, previously recorded as `deep_research_plan` (§32.84, migration 0038);
`work_record` — the evaluator that keeps a conversation's work record (§8.6.1, §32.123,
migration 0084), a post-turn call no existing member describes; and `follow_ups` — the call that
writes the questions beneath an answer (§7.11, §32.124, migration 0086), which proposes the
student's next message, as no other member does. `follow_ups` is the one post-turn call that is
**platform cost** rather than the student's (founder decision, 2026-12-14), so rule 2 below does
not apply to it and it is in neither of the reporting sets of student-charged post-turn work.

**Generation and compute purposes are separate. [DECIDED — founder, 2026-10-14]**
PostgreSQL's `model_purpose` and `Purpose` carry exactly the generation values above.
Ledger-only calls use `ComputePurpose`: `embedding` preserves the existing cost value;
`reranking` identifies hosted cross-encoder compute. Neither creates a generation row.
Query embeddings and hosted reranking are attributed to the request that caused them
(hosted reranking since §32.83); corpus embeddings follow §18.9 Group C. Development
activity remains orthogonal.

Two rules attach to this and both are architectural, not conventional:

1. **Auxiliary calls append, never prepend.** Compaction, memory extraction, title generation, Deep Research planning and Council cross-review each replay the unchanged system prompt + tools + history and add **one trailing user message**. Prepending or introducing a distinct system prompt invalidates the provider's prefix cache before the shared content, which is the single largest identified input-token lever in the product. **[EVIDENCE + ARCHITECTURE — synthesis §2.2; §32.32]**
2. **Auxiliary calls are billed to the student, charged exactly to the turn that triggered them** (§18.3, §18.6). `router`, `memory_lifecycle`, `compaction`, `title`, `skill_selection` and `work_record` all descend from a specific user turn or action, and each is attributed to that turn's `reservation_id` rather than metered as a separate student-visible action. A model call with **no** triggering turn remains platform cost, and §18.9 is the complete register of those. **[DECIDED — founder, 2026-08-21; supersedes this document's prior architecture decision]**

### 9.5 Reasoning temperature

Eulen exposes a user-facing reasoning control, persisted as a per-user default and carried across sessions. **[DECIDED — §4.2.4]** §4.2.4 names it Low / Medium / High; since 2026-11-07 its levels are the ones the served model offers (below, §32.103).

**The hard constraint:** changing this setting must **never** disable, remove, or degrade any surrounding tool or infrastructure — web search, memory, attachments. It adjusts reasoning intensity and response weighting, nothing else. It is wired as an isolated parameter to the inference layer, **architecturally decoupled from every tool-availability flag**, so a future engineer cannot accidentally couple "High reasoning" to "web search enabled." **[DECIDED — §4.2.4]**

Enforcement is structural, not documentary: the tool-selection function's signature **does not receive the reasoning parameter at all**, and a test asserts that the set of tools offered for a given turn is identical across every level the served model offers, holding every other input fixed. **[DERIVED + ARCHITECTURE — §32.33]**

**The levels are the served model's, not a fixed Eulen ladder. [DECIDED — founder, 2026-11-07, §32.103]** A student chooses among exactly the reasoning levels the served model offers, and each goes on the wire under its own name — no aliasing, no step-up mapping. They are configuration (`INFERENCE_REASONING_LEVELS`, with `INFERENCE_DEFAULT_REASONING_LEVEL` and `INFERENCE_INTERNAL_REASONING_LEVEL`), and readiness checks every configured level against the served model's `/models` entry (`effort.supported_levels`), failing by name where one is not served. For `deepseek-flash`:

| Level | On the wire | Exposed to users? | Output cap |
|---|---|---|---|
| `none` | thinking off | Yes | 16,000 |
| `low` | `low` | Yes; also the **internal level** for router, memory lifecycle and titles | 16,000 |
| `high` | `high` | Yes — **the default** | 96,000 |
| `max` | `max` | Yes — the plan ceiling's top level (Idle is offered every level but the highest) | 128,000 |

`medium` and `xhigh` are accepted by the route and silently run as `high`; they are not levels, because offering a name that behaves as another is the aliasing this rule rules out. When the served model changes, the configured levels change with it, and a student's saved level that the new model does not offer falls back to the default. The 2026-08-25 rule that Eulen never sends `none` is superseded by the same decision: `none` is a level a student can pick.

**Measured 2026-09-20 on the previous provider, under the ladder §32.103 replaced, and one premise of that ladder's shift is not what it was assumed to be.** `eval/thinking/` ran 504 real academic turns through the production turn path at every effort the route accepts. Paired on the same task, the route's seven values are **three behaviours**, not seven: `minimal`, `low` and `medium` are statistically indistinguishable from one another in reasoning tokens (every pairwise p > 0.19), and the one decisive step is `medium` → `high`, worth **+2,832 reasoning tokens** (p = 4.6e-08). So that ladder kept three distinct behaviours rather than four: the internal rung (`low`) and a student's Low (`medium`) were the same behaviour. The offset's *other* justification stood at the time — `none` was never sent, and the internal rung was never dearer than a student's cheapest — and no rung moved. **[EVIDENCE — `eval/thinking/REPORT.md` §2]**

**Quality did not separate the rungs, and the default stood** — its wire effort, `high`, is the default level today. No arm differed materially from any other on a preregistered rubric judged by three independent sources; the reliability gate failed on English (α = 0.392 against a 0.40 floor) so no winner is declared, and the decision rule's provisional pick did not replicate on a held-out split. `DEFAULT_REASONING_TEMPERATURE` **stays `MEDIUM`**. **[DECIDED — founder, 2026-09-20; `eval/thinking/REPORT.md` §8]** What the run did change is what surrounds the dial: six defects, four fixed, and both provider timeouts resized from the measured latency distribution at this default.

**[ARCHITECTURE — §32.34]**

**Tier gate.** Idle gets every level the served model offers except the most intensive (today `none`, `low` and `high`); Plus, Pro and Max get them all (`max` included); Max additionally gets prioritized compute (§20.2). On Idle, the most intensive level is **visible but locked**, not hidden — the API returns the option with an entitlement flag, and the server refuses the parameter if sent. **[DECIDED — §4.9.2; `EULEN_UX_BLUEPRINT.md` §6.5]**

**Council carries its own, independent dial** (§13.4). It is a separate stored preference, settable differently from the Chat default. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §7.6]**

### 9.6 Structured output

At least four subsystems need reliable structured output from a model that cannot be fine-tuned: the grounding-need router (§10.2), the Deep Research escalation threshold (§12.2), the memory ADD/UPDATE/DELETE/NOOP judge (§11.3), and Council's cross-review pass (§13.3).

**Stack: JSON-object mode with the schema inlined, then `json-repair` and Pydantic validation** (`inference/structured.py`). **[DECIDED — founder, 2026-12-15]** The served route documents `response_format` as `text` or `json_object` only and refuses `json_schema` with a `400` on every call (`eval/reservations/AUDIT.md` R18; `eval/launch/deepseek_api_contract.json`), so no `json_schema` request is ever made: every structured call asks for a JSON object, carries the response model's schema in one trailing user message, and is validated locally. One retry follows an answer that did not validate; an answer cut off at its output bound is not retried. **[MEASURED + ARCHITECTURE — §32.10]**

`outlines` and `guidance` are ruled out by architecture, not preference: both require logit access a managed provider does not expose. **[EVIDENCE — synthesis §4.1]**

### 9.7 Prompt-artifact discipline

Eulen cannot fine-tune the served model (`AIMWARE_CONCEPT.md` §4.2.1). The only remaining lever for improving classifier accuracy is prompt/demonstration optimization. `dspy` is the correctly-shaped tool, used strictly as an **offline compiler producing a frozen prompt artifact**, checked into the repository and versioned — **never a runtime dependency on the request path.** It is applicable only once labelled data exists for at least one of the three target classifiers, which it does not yet. **[EVIDENCE + ARCHITECTURE — synthesis §2.15; §32.35]**

### 9.8 Model-visible content is a reviewable artifact

Every backend module that contributes model-visible content carries a mandatory `## Model Experience` block in its module docstring stating: exactly what text it puts in front of the model, what that costs per request, and whether it invalidates prefix-cache reuse.

This is not documentation flourish. It is the mechanism by which the founders' economic framing becomes reviewable in code review, before production pays for it, and it is checked by a lint rule in CI. **[EVIDENCE + ARCHITECTURE — synthesis §2.16; §32.36]**

---

## 10. Retrieval & Knowledge Layer

### 10.1 What grounding means here

Baseline grounded retrieval is **universal across every tier, including Idle** — it is core to Eulen being an academically-grounded assistant rather than a generic chatbot, and cannot be tier-gated. **[DECIDED — §4.4.2]**

The academic source stack and Firecrawl are **native, non-toggleable infrastructure**, invoked automatically by the routing layer when the model determines they are needed. **Web search is a user-toggleable capability**; once enabled, invocation within it is agentic and per-turn — the student never fires individual queries. **[DECIDED — §4.10.1]**

Sources available to a turn:

| Source | Nature | Toggleable |
|---|---|---|
| Book library (university/major/global silos) | Internal, §10.3–§10.5 | No |
| Personal Library items and attachments | Internal, user-owned | No (but explicitly scopable, §10.6) |
| Firecrawl | External, native | No |
| Web search | External | **Yes**, per §4.10.1 |
| Crossref / DOAJ / PubMed / arXiv / Springer free tier | External, metadata + credibility | No |

### 10.1.1 The source-priority hierarchy — no source is a single point of failure

**Sources are ranked by quality and efficiency, with the book library carrying the highest default priority. Where the required material is not found in a source, retrieval falls back to the next source in the hierarchy, and so on down.** **[DECIDED — founder, 2026-08-21]**

This generalises the silo fallback in §10.5 from *within* the book library to *across the whole source stack*, and it is the single most consequential structural principle in this section, because of what it makes true:

**No source's absence, incompleteness, or unavailability is a failure, a blocker, or a degradation of the process.** It means that source is unavailable and retrieval proceeds down the hierarchy. Three cases the founder has confirmed resolve this way rather than as exceptions:

| Case | Resolution |
|---|---|
| **The book library is incomplete or not yet built** | It is treated as one paper source among others, holding the top priority slot. Its infrastructure is being prepared, and its turn comes as the corpus is built. **It is explicitly not a launch blocker** — retrieval simply starts one rung lower until the corpus exists **[DECIDED — founder, 2026-08-21]** |
| **Elicit is unavailable** — now permanently, by founder decision of 2026-09-18 removing it as a dependency and as a candidate | Not a blocker, not a failed process, not a degraded one; this is the case the principle was written for, and the removal exercised it rather than tested it. The Elicit rung is skipped and retrieval continues **[DECIDED — founder, 2026-08-21; exercised 2026-09-18]** |
| **A silo, index or provider errors or returns nothing** | The `absent` / `empty` / `error` states of §10.11 are **fallback triggers, not terminal conditions** |

**One document is never taken from two rungs; one rung may give several passages of one document.** The rule is applied between rungs (`retrieval.descend`). Until 2026-12-11 it was applied to every passage, so a question about one long source was answered from a single passage of it however many the rung had ranked.

**Default ordering.** Only "book library highest" is founder-decided; the ordering beneath it is set here and is tunable against §10.13's harness rather than fixed by fiat. **[ARCHITECTURE — §32.71]**

```
1. Book library            university+major silo → major → global   (§10.5)
2. The student's own material   Library items, attachments          (§16.1)
3. Academic sources        OpenAlex / DOAJ / PubMed·PMC / arXiv / Springer   (Elicit removed, 2026-09-18)
4. Firecrawl's research index   abstract-level, passage-enriched    (§10.9, §33.1/6)
5. Web search              only if the student has enabled it       (§4.10.1)
```

Three implementation requirements follow, and none is optional:

1. **The hierarchy is configuration, not control flow.** Sources are registered with a priority and a health state; adding one when a contract lands, or removing one when it lapses, is a configuration change. Nothing about a vendor's contractual status may be reachable from a code path that would need editing to survive it.
2. **Descent is bounded by budget, not just by exhaustion.** Walking every rung on every turn would multiply latency and cost. Descent stops at the first rung that satisfies the turn, and is capped by the turn's own budget (§18.5) and a per-turn rung ceiling, which only the rungs that were asked count towards. The ceiling is five, every rung (`RETRIEVAL_RUNG_CEILING`). It was three until 2026-12-25: the first two are always consulted, so a question that needed papers could never reach the web, however few passages it had. **[DECIDED — founder, 2026-12-25; §32.148]**
3. **What was actually consulted is recorded per turn** in `retrieval_events` (§10.11), including rungs skipped and why. Without that, a quality regression caused by a silently unavailable source is indistinguishable from a model regression.

**One honesty constraint carries through, unchanged.** Falling back is not the same as pretending. When the answer came from a lower rung than the student would expect — general web results rather than course material or peer-reviewed literature — the response says so. §22.4's hard rule stands: **a non-academic source is never presented as an academic one**, and the hierarchy's tolerance for missing sources must never become tolerance for misrepresenting which one answered.

### 10.2 The routing layer

A **routing/classification step ahead of generation** determines whether a turn needs grounded retrieval at all; purely conversational turns (greetings, casual exchange, clarifying questions) do not trigger it. **[DECIDED — §4.4.2]**

Implementation:

- One structured-output call (§9.6) at `purpose = router`, on the internal reasoning rung (§9.5), returning a Pydantic model: `needs_retrieval: bool`, `sources: list[SourceKind]`, `scope_hint`, `deep_research_score: float`, `detected_language`, `retrieval_terms`, `retrieval_phrases`, `skills`.
- **`deep_research_score` is the same classification's second threshold**, not a separate call: deep-research escalation extends the same classification rather than duplicating it. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §6.3]**
- Results are cached briefly per (thread, the message the turn stands beneath, normalised turn), so a resend or a regenerate does not re-pay for classification, and the same words after another answer are classified again.
- **The router never fires the escalation prompt for a tier that cannot act on it.** For an Idle student, the second threshold is moot regardless of what the turn needs (§12.4).

**The router narrows only the external rungs. [DECIDED — founder, 2026-10-21]** `sources` decides which of the academic stack, the paper index and the web a turn may consult; the book library and the student's own material are consulted on every turn that needs retrieval, whatever it names (`sources.ALWAYS_CONSULTED`). It used to narrow those two as well, and on the 2026-10-20 gold generation it left the book library unread on 179 of 211 turns before anything was searched — not the "fall back when the material is not found" of §10.1.1. Both are Postgres reads with no vendor behind them; naming only them still tells the descent that the external rungs are not worth their cost for this turn. The menu the classifier reads names each source by the value the response schema accepts (`book_library`, `academic`, `web_search`, …): it used to spell four of five differently, and an answer in the menu's spelling failed validation and was retrieved unclassified.

**What the router treats as conversation (2026-10-22).** The instruction once told the model that retrieving for conversation "is the expensive mistake here". The model read "needs material retrieved" as "cannot be answered from what I know", and classified research questions as conversation: 12 English and 4 Arabic gold questions in the 2026-10-21 generation, 6 to 26 percent of each C4 split. Each one became an ungrounded answer. Retrieval is now skipped only for the conversation itself: a greeting, thanks or goodbye; a question about the assistant; a request to rewrite, shorten, translate or reformat what it already said; a question about its previous answer that brings in no new subject; study planning and encouragement. Any subject needs retrieval, even a bare title or one the model could answer from memory, and doubt resolves toward retrieving. That is the asymmetry `RoutingDecision.needs_retrieval` already states. Measured on 811 cases before and after (`tools/router_eval.py`, `eval/router/`), research-question recall rose from 0.925 / 1.0 to 1.0 / 1.0 on gold (en / ar), from 0.859 / 0.884 to 1.0 / 0.996 on C4, and from 0.684 / 0.579 to 1.0 / 1.0 on the conversational set. Specificity on that set also rose, from 0.806 / 0.871 to 0.903 / 0.935.

**The router's own output bound, 4,096 tokens. [DECIDED — founder, 2026-10-22]** The router shares the internal rung's 16,000-token cap with the memory judge and titling, and 9 of 1,157 recorded router calls ran to that cap. Each held its turn 160 to 415 s before the turn fell back to unclassified retrieval. After the revision, the longest of 811 answers was 1,199 tokens. `inference_max_output_tokens_router` bounds the router's request (`InferenceRequest.max_output_tokens`, read through `InferenceClient.output_bound` by the payload and by metering alike), so a runaway costs about a minute. The other internal purposes keep 16,000.

**The router runs on every turn**, so it is the highest-volume model call in the product. It runs on the internal rung (§9.5), is small-output, and is prefix-cache-friendly by construction (§9.4), and it is the first target for the `dspy`-compiled artifact in §9.7.

### 10.3 Book library ingestion

#### 10.3.1 Sourcing and the legal gate

The pipeline is: physical textbook acquisition from Jordanian universities → in-house manual scanning, university by university → OCR text extraction → text cleaning → chunking and filtering (discarding front matter, indices, boilerplate, page furniture; retaining core academic content) → retrieval-index ingestion. **[DECIDED — §4.3.1]** Page furniture is running heads, footers and page numbers; a footnote is content, and so is a line in the margin of one page alone (§32.87).

**A standing sourcing principle gates the entire pipeline: Eulen will not scan, ingest, retrieve, or use any textbook for commercial purposes unless that material has already been legally cleared for such use, with no outstanding copyright or licensing issue.** **[DECIDED — §4.3.2]**

This is enforced in the schema, not by process discipline: `corpus_documents.licence_cleared_at` is `null` until clearance is recorded, and **the retrieval query filters on it unconditionally.** An uncleared document can be ingested and indexed for internal evaluation but can never be returned to a student. The clearance record itself is out of this backend's scope; the flag it sets is not. **[DERIVED — §4.3.2]**

#### 10.3.2 Born-digital vs. scanned branch

**Before any OCR or GPU second is spent**, the pipeline branches: a born-digital PDF with a usable text layer is extracted directly and exactly; only a scan takes the OCR route. Spending VLM compute on a document that already carries text is pure waste, and `AIMWARE_CONCEPT.md` §4.3.1 describes the pipeline linearly without this branch. **[EVIDENCE + ARCHITECTURE — synthesis §2.7; §32.37]**

#### 10.3.3 Quality gates

Three gates, each cheap, each closing a named silent-failure mode. All three write to `corpus_chunks.quality_flags`, and the standing discipline is **flag rather than delete** — suspect content is marked and resolved at the retrieval boundary where context exists, never dropped silently at parse time. **[EVIDENCE + ARCHITECTURE — synthesis §2.7; §32.37]**

1. **Per-page extraction confidence**, computed from several near-free signals: replacement-character ratio (`>= 0.3` routes to OCR fallback), characters-per-page floor, glyph coverage against the page's declared script, image-area ratio, and tagged-vs-untagged structure. This routing decision **publishes its own precision/recall**, measured against a held-out sample — because that ratio *is* the ingestion cost model, and a triage running at, say, 42% precision means over half its expensive backend calls are provably wasted.
2. **Repetition/degeneracy detection on OCR output.** Dense-page VLM OCR has a real, verified failure mode: silent repetition collapse. A duplicated paragraph poisons a retrieval index invisibly — it throws no error, it just degrades every later answer. An n-gram repetition check runs on every OCR'd page and flags the page rather than admitting it.
3. **Language/script check** — a page whose detected script does not match the document's declared language is flagged, which is the cheapest available detector for an Arabic page silently decoded as garbage.

#### 10.3.4 Engine selection, and the acceptance gate that must precede it

**Docling (MIT) is the structural parser**, called directly as a Python library. `opendataloader-pdf` is a challenger that must earn a JVM in a Python/FastAPI stack: its own published benchmark rates Docling above its local mode (0.882 vs. 0.831 overall; 0.887 vs. **0.489** on tables), its own best score is achieved *by calling Docling*, and it has no daemon mode — every conversion spawns a fresh JVM, against its own speed-experiment log showing a resident worker is 3.3× faster. **[EVIDENCE + ARCHITECTURE — synthesis §2.9; §32.12]**

**The Arabic acceptance gate has run, and it chose the engine.** The gate was the highest-priority experiment in the research effort, because shipping the book library without it would risk a corpus that silently does not work in one of Eulen's two equal languages (§22.1). The evidence that the risk was real, not hypothetical:

- Neither `Unlimited-OCR` nor `opendataloader-pdf`'s deterministic core has demonstrated Arabic competence; the latter's Java core has **zero bidi handling**, and its only Arabic path is a transitive `python-bidi` dependency pulled in by `easyocr` under an optional extra.
- `PaddleOCR-VL` (Apache-2.0) is the **only** model examined across the whole research effort with a published, quantified Arabic document-parsing number: edit distance **0.122**, against Qwen2.5-VL-72B's 0.405 and MinerU2.5's 0.978.
- Two ready-made evaluation assets exist off the shelf: **KITAB-Bench** (ACL 2025, 8,809 samples) and **Misraj-DocOCR** (400 expert-verified Arabic images), to be paired with 20–30 real scanned Jordanian textbook pages including phone-camera captures, plus ~10 digital Arabic PDFs, measured with `pdfplumber`'s char-level output as the harness.

Bake-off candidates, ranked by evidence strength: `PaddleOCR-VL`, `QARI-OCR`, `Baseer`, `Docling`, and `Surya`/`RapidOCR` as the low-cost OCR tier — with **Surya's OpenRAIL-M weight licence flagged as a commercial blocker, not merely a technical consideration** (§28). **[EVIDENCE — synthesis §2.6; RUN — §33.1 item 1]**

The pipeline is built **engine-agnostic** — every engine sits behind one `DocumentParser` protocol emitting the §10.4 chunk schema — so the gate's outcome changed a configuration value and a dependency, not the pipeline, which is exactly what adopting Azure cost.

**The gate has since run, and it established two things rather than one.** The first is the engine: Azure AI Document Intelligence (`prebuilt-layout`) was adopted on a measured comparison against thirteen other candidates, and `INGESTION_OCR_ENGINE` and `INGESTION_OCR_HANDWRITING_ACCEPTED` are the configuration values the report set (`eval/ocr/README.md`, `eval/ocr/acceptance-v1/report.json`). The second is **capture quality**, which §33.1 item 1 calls the irreversible variable: a wrong engine costs re-OCR compute because the page images are retained (§4.3), while a poorly captured corpus is a re-scan or a permanently degraded index. That standard now exists as a measurement rather than a preference — `eulen/knowledge/ingestion/capture.py` states it as a local, deterministic assessment for the scanning operation to apply at acquisition, and its thresholds are read off degradation curves `tools/ocr_capture_quality.py` produced by scoring the adopted engine at each level of resolution, JPEG compression, skew, contrast and blur (`eval/ocr/capture-quality-v1/report.json`). Where the standard is applied operationally, and the acquisition requirements it sets for the scanning operation, are in `OPERATIONS.md` §7. **It is an acquisition standard, and on an uploaded image it is advice, never a gate.** Every uploaded image is assessed on arrival; a capture below a floor is read anyway and its chunks are flagged `low_extraction_confidence` — §10.3.3's own discipline, flag rather than delete — so retrieval ranks it below what was read from a good capture. It is not enforced as a refusal for three reasons, each measured or sourced. *The floors do not describe the files students upload*: they were read off dense full-page Arabic scans, the sharpness floor is a content-dependent Laplacian variance by its own docstring, and a one-line screenshot (640×120), a note on a card (300×100) and marker on a whiteboard are each plainly legible and each `retry` under it (`test_capture_advisory.py`). *The hosted engines this product could have chosen publish minimum-quality guidance and return quality signals with the result; none pre-rejects* (Azure Document Intelligence: 12-pixel text height on a 1024×768 image, 50×50 to 10,000×10,000 pixels; Google Document AI and AWS Textract report image-quality scores). *The costs are asymmetric*: a wrongly read poor image costs a few cents; a wrongly refused legible one costs the student their material and recreates the "try uploading it anyway" state §7.6 exists to remove. The book-library scanning operation, where re-photographing is possible and pages are dense, remains where the standard is applied as a requirement (`OPERATIONS.md` §7). The corpus it was measured on, and the e-Marefa/Arcif sourcing investigation behind it, are in `ARABIC_OCR_CORPUS_SOURCING.md`: e-Marefa's full text is subscription-only and cannot be lawfully reproduced into a corpus, so it is excluded, and Arcif supplies the frame of canonical Arabic journals and disciplines without being a content source.

#### 10.3.5 Continuous ingestion is not MVP

Expanding the one-time scan-and-index pass into an ongoing pipeline is explicitly future scope. **[DECIDED — §6.1]** The schema does not preclude it; no scheduler entry exists for it.

#### 10.3.6 Chunk lifecycle: superseding, purging and retention

**[DECIDED — founder, 2026-09-22]** A chunk whose document was *replaced* is retired, not deleted; a chunk whose document is *erased* is deleted, citations included. A file a student takes out of their Library is neither: it is hidden and kept whole (founder, 2026-10-16; §4.6). `eulen/knowledge/lifecycle.py` owns both, and every path that used to delete chunks calls one of them by name.

**The defect this closes.** `message_citations.chunk_id` is a real foreign key onto `corpus_chunks`, because §6.2 promises the passage rather than the title and a citation resolving to nothing cannot keep that promise. Every replacement path nevertheless deleted the chunks it replaced — so the first time a student cited a source that later changed, Postgres raised a foreign-key violation. On the external rung that is the *request path*, and `materialise_all` swallowed it as "an external result could not be materialised": the student lost that source silently, and lost it again on every later turn, because the body still differed. On a Library removal the deletion simply failed. Measured on live turns during the reasoning-effort sweep; see `eval/thinking/REPORT.md` §3.6. **[EVIDENCE — measured 2026-09-20]**

**Two guarantees were in tension and superseding satisfies both rather than choosing.** A citation must stay resolvable; superseded text must not stay retrievable. `corpus_chunks.superseded_at` holds the row so the citation resolves and §10.12 still verifies a quotation against the text that was actually quoted, while §10.5's eligibility predicate stops returning it so nothing new can ground on it.

**Retrieval and resolution are given different answers, deliberately.**

| Read | Sees superseded chunks? | Why |
|---|---|---|
| `ranking.eligible()` — the hybrid arms | no | a superseded chunk is not what the document says any more |
| the visual arm's page-to-chunk resolution | no | filtered separately: that path does not pass through `eligible()`, and supersession is a fact about a chunk, not its document — a re-ingested document holds retired and current chunks under the same `(document_id, page)` |
| `corpus.chunk_texts()` — §10.12's verification | **yes** | the question is "what did this citation point at", and that does not change when the document moves on |
| the citation renderer | **yes** | same reason |

The predicate sits inside `eligible()` on the same parameterless terms as §10.3.1's licence gate: there is no caller for whom retired text is the right answer, so there is nothing for an argument to select. Superseding also deletes the chunk's embeddings — a vector exists only so a chunk can be *found*, and a retained one would leave the ANN index carrying an entry that can only ever be filtered back out.

**Retention.** A superseded chunk that nothing names is deleted by a daily scheduled sweep (§24.1) once it is older than `CORPUS_RETENTION_DAYS`. One that an answer or a Writer document cites, or that a saved passage was taken from, is kept for as long as that exists, whatever its age — retention here is a consequence of the citation guarantee, never an exception to it. The horizon exists because a citation is written *after* its turn finishes streaming, so a document re-ingested mid-turn briefly has retired chunks nothing references yet.

This is §10.3.3's own standing discipline — **flag rather than delete, resolve at the retrieval boundary** — applied to a chunk's lifetime instead of its quality.

#### 10.3.7 Re-runs, retained page images and what a run costs

**A book-library run is re-runnable and tells apart what changed.** Documents are keyed on the content digest, and each row carries the `ingestion_version` of the pipeline that read it (`knowledge.ingestion.INGESTION_VERSION`, bumped whenever a change makes an earlier reading worse; its docstring is the changelog). A document whose digest matches *and* whose version is current is skipped. One whose digest matches but whose stored reading is older is **re-read**. One whose digest matches but whose manifest metadata changed — title, silo, language, licence — is **reconciled without re-extraction**: the metadata is updated, chunks are re-lexed under a changed language, and a licence clearance is applied in either direction (logged), so clearing a book *after* its first ingest takes effect on the next run rather than never. A page an earlier run could get no vector for is given one in the same step, from the text already stored. The report counts `documents`, `skipped`, `updated`, `failed` and the OCR pages billed.

**A book's rows are written in one transaction with no network call in it.** Its vectors, page renders and page objects are made first, because the shared corpus's word statistics (§32.97) are counted under one lock that a live turn's web and paper results wait for too. A failure before the commit leaves page objects no row names, and the daily sweep deletes those once they are fourteen days old (`lifecycle.sweep_orphaned_page_images`).

**Page renders are first-class rows.** Every page the retrieval and citation paths show a student is stored content-addressed (`page/<sha256>`) and recorded in `corpus_page_images` (`document_id`, `page`, `storage_key`), for both the batch path and the upload path. A citation resolves to its page image through `GET /v1/citations/{citation_id}/page`, which signs a short-lived read of the exact object the cited chunk's page was rendered to; it is reachable only through a verified citation in an answer the viewer can read (never by page number — a book's pages are not served by address), and a page of another student's private upload is refused even inside a shared answer. A born-digital upload has no page render — the student's own file is what the highlight is drawn over — so `GET /v1/citations/{citation_id}/source` names that file instead: which of the viewer's own live, ready Library uploads or attachments the citation quotes, with the file's type and the chunk's page and rectangle, never a URL (the file is read through its own route, after that route's ownership check) and never another student's file. Removing a Library item keeps its page rows and objects (§4.6); only an operator's erasure removes them, and only the objects nothing else references.

**A failed document still pays for what it read.** The hosted OCR service bills each page it analysed whether or not the document later fails. A failure therefore carries the number of pages already billed (`DocumentParseError.billed_units`), and both paths record that spend (the batch against the run's OCR ledger, an upload against its hold, which is released in full, so the student pays nothing and the cost is Eulen's, §18.5) rather than reporting a failed document as free. OCR for one document runs a bounded pool of pages (`INGESTION_OCR_CONCURRENCY`, default 4, ceiling 15 — the service's published default quota), retries throttling and transient transport errors per page with the service's own `Retry-After` honoured, and stops starting new pages once any page has failed for good. The pool is fed from a stream of pages rendered one batch (eight pages) ahead and taken only as a worker frees up, so it is as wide as the setting says at every value up to 15 and never waits on the slowest page of a group; the pages held in memory are at most the pool's width plus two batches, whatever the book's length.

**A scanned book resumes where it stopped, and no page is bought twice.** The first build kept nothing between attempts, so a book that failed on page 290 of 300 was read again from page 1 and every page already read was bought a second time (§24.3 assumes at-least-once execution, so this was the expected cost of the first failure, not an edge). `ocr_page_results` (`knowledge/ingestion/checkpoint.py`) is the fix, in two writes per page. *Submitted*: the vendor's operation id, written the moment the analysis is accepted — the service keeps an analysis for 24 hours behind that id (Microsoft Learn, *Document Intelligence analyze response*), so a worker that dies while the service finishes a page leaves a result the next run collects with a `GET` rather than buying again (`AzureDocumentIntelligenceEngine._collect`; a lookup that finds nothing falls back to reading the page). *Completed*: the page as the engine's mapping produced it, written the moment it is mapped — the durable half, independent of the vendor's retention. The next run asks the checkpoint first and sends only the pages it has no answer for; a re-read triggered by a pipeline-version bump therefore re-chunks without re-OCR, and the report's `ocr_pages` counts pages actually billed, which is also what the student is charged.

The guarantees, each tested: *idempotent* (keyed on the digest of the exact PNG the engine was shown, scoped to one document; the same pixels in the same document are one row, and two identical pages of a book are read once); *versioned* (`checkpoint_fingerprint` names engine, model, API version and `RESULT_MAPPING_VERSION`; a row under another fingerprint is never reused and is pruned when the document finishes, so a model or mapping change cannot serve yesterday's reading); *safe under retries and concurrency* (`INSERT .. ON CONFLICT DO UPDATE` on the primary key, and a finished row is never downgraded to a submitted one); *best effort* (a checkpoint that cannot be read is a miss and one that cannot be written is logged — it costs a page's price, never the document); *private* (a checkpoint belongs to one document and is removed with it by `lifecycle.purge`; it is not a cache shared between students, and a scope that never produced a document is swept after fourteen days by the retention sweep). Only the adopted engine checkpoints. The local ones run on hardware Eulen already pays for and cost nothing to re-read; the other billed one, the chat provider's OCR API, was tested and not adopted (§32.12), and a scan it fails on is read again from its first page.

**What is left, with the reason.** A page whose analysis was accepted by the service in the instant before the worker died, before its id reached the database, is read again: nothing on our side knows its id, and the service offers no way to find an analysis by anything else. That window is one database write wide per page in flight — at most `INGESTION_OCR_CONCURRENCY` (default 4) pages, about four cents at the layout model's list price — and is the whole of what can be lost, against the whole book before.

### 10.4 The chunk and grounding schema

**Every retrieval chunk stores `(document_id, page, bbox)`.** This is a hard ingestion-pipeline requirement, not an optimisation.

The reason it is mandatory: `EULEN_UX_BLUEPRINT.md` §6.2 promises "the passage, not just a title — exactly where the claim came from," and **that promise silently depends on the parse stage emitting coordinates**, which no Eulen document previously required. Adding the columns later means re-ingesting the entire corpus. Three independent sources converged on rectangle-addressed provenance as the right primitive, and the frontend counterpart already exists: `@anaralabs/lector` (MIT, headless, Radix-slot-composable, therefore compatible with the shadcn/ui-exclusivity constraint, which was superseded 2026-12-04, §33.4) exposes `HighlightRect = {pageNumber, top, left, height, width}` and `scrollToHighlightRects()`, composing with a PDF-point→percent coordinate transform. Its Arabic/RTL story is inherited from `pdf.js`, which implements the Unicode Bidirectional Algorithm itself. **[EVIDENCE + ARCHITECTURE — synthesis §2.1; §32.38]**

Every box is measured on the page as it is shown, so a `/Rotate` and a `CropBox` inside its `MediaBox` are settled before the box is stored: Docling reports points on the turned and trimmed page, an OCR engine pixels on the rendered image, and `knowledge.geometry.normalise` makes fractions of the page of either.

Chunking parameters (target token size, overlap, structural boundaries) are tuned against the §10.13 evaluation harness, not fixed by fiat here.

### 10.5 Silo selection and fallback

Textbook content is indexed across **three simultaneous layers**, prioritized dynamically by whatever onboarding information the student actually provided:

1. **Per-university silo**
2. **Per-major silo**
3. **Global index with metadata filtering** — the fallback covering everything

Retrieval prefers the most specific available silo (university + major) and **falls back gracefully** as onboarding data gets sparser, rather than requiring complete onboarding to function. **[DECIDED — §4.4.4]**

Implementation is a **single query against `corpus_chunks` with metadata predicates and a scope-derived boost**, not three physically separate indexes. Physical separation would triple index maintenance and make the fallback a multi-query orchestration for no retrieval-quality gain; the silo is a *scoping and ranking* concept, and metadata filtering expresses it exactly. **[ARCHITECTURE — §32.39]**

Ranking pipeline, per turn:

```
hybrid candidate generation  (pgvector ANN + Postgres full-text/BM25)
        ↓
silo boost                   (university+major > major > global)
        ↓
credibility adjustment       (§10.7 — academic sources only)
        ↓
cross-encoder rerank         (hosted GPU route, top ~40 → top k)
        ↓
capability state recorded    (§10.11)
```

The cross-encoder rerank is a deliberate "better results at fewer tokens" move: it removes passages that would otherwise consume context budget without earning it. **[EVIDENCE — synthesis §4.3]** It runs as a **hosted, GPU-backed stage** reached over the model gateway's `/rerank` route, not in-process on the request host. A multilingual cross-encoder measured **~2.4 s per candidate on four CPU threads** (`eval/launch/free_stack_rerank.json`) — ~93 s at the forty-candidate bound, against this descent's eight seconds — so an in-process CPU stage would be a cost paid in full and a benefit never collected, because the stage degrades to the pre-rerank order when its rung's deadline expires. Measured on the hosted route with production-shaped payloads, forty documents take 1.3 s at the median and up to 4.8 s (`eval/launch/rerank_latency.json`) — not the tens of milliseconds this paragraph once assumed — so the call is bounded by a 5 s ceiling **and** by what its rung has left (`rerank.bounded`): the stage uses the time the descent already allows and never extends it, where a fixed three-second bound kept the unreranked order on a fifth of English turns in the 2026-10-20 gold generation. The gateway's address and the model are **configuration, never hardcoded** (§30.3); the request is the gateway's `{model, query, documents, top_n}`, answered by `{results: [{index, relevance_score}], usage}`. Candidates are bounded by `retrieval_rerank_candidates` before the model sees them, the call carries its own hard timeout, and **every failure path keeps the ranking in front of it** (§32.44) — so the stage's availability is never a gate on grounding. **[ARCHITECTURE — 2026-09-29; closing the C3 work item]**

**A slow rerank request is hedged, and a single candidate is not sent (2026-10-22).** A rerank's latency is the provider's, not its payload's. In a retrieval-only replay of all 211 gold turns:

- two-document book-library reranks ran from 0.4 s to the 5 s ceiling;
- the same small call measured 0.31 s at the median on a warm connection and 0.71 s on a new one;
- a slow first rerank left the academic rung less of its deadline, so its rerank timed out as well. 7 English and 5 Arabic turns kept the unreranked order.

When a request has not answered after `retrieval_reranker_hedge_seconds` (1.5 s, above the warm and cold p90s), `HostedReranker._post` sends one duplicate and uses whichever answers first; a transient refusal from one is used only once the other has nothing better. Simulated over the replay's latencies, five-second outcomes fall about tenfold, and a duplicate goes out on about a fifth of calls. Every response that completes is charged; a request cancelled in flight returns no receipt, as a timed-out call never has. A one-candidate shortlist is not sent at all, because its one order needs no call: that was 46 of 196 library reranks in the replay. Neither change alters the order a rerank returns.

**The relevance floor reads each candidate's own evidence (2026-10-21).** `ranking.relevance` weighs a candidate's lexical strength with its **real** cosine similarity — computed for every merged candidate, not only for the nearest neighbours the vector arm listed, whose cut falls closer to the query as the corpus grows — and judges a chunk with no vector under the deployment's model (not yet embedded, or a model change before `knowledge.reembed`) on its lexical arm alone, as §11.6 requires. Before, such a chunk was capped at `0.45 × strength` beneath a floor derived for two arms and was admitted only with nearly every query term. The order is unchanged: `blend` still fuses what each arm listed, because ordering by every candidate's similarity measured worse in Arabic (nDCG@8 0.888 → 0.877), and the founders' 0.42 floor re-derives to the same operating point (`eval/launch/relevance_floor.json`). A file the student named has no floor (§10.6).

**A question in another language is also asked in English (§32.148).** A chunk is lexed in its document's language and a question in its own, so an Arabic question shares no word with an English page, and likeness alone had to reach 0.764 to clear the floor. Beside its own words, such a question is now searched by the router's English ones (`SourceRequest.in_english`), in the book library and in the student's own files, and a candidate is weighed by the better of its two strengths. No model call is added and the floor stays. On the recorded vectors of `eval/gold/v2` and the router's recorded words (`eval/router/runs/revised-2026-10-22.jsonl`), with Postgres' English lexing emulated, no English passage clears the floor for any of the 105 Arabic questions, none of which it answers; and the passage that answers an English question carries enough of those words that a likeness of 0.28 admits it at the median and 0.55 at the 90th percentile. The set has no question whose answer is in the other language, so the gain itself is unmeasured. An English question against Arabic material is unchanged: the router writes no Arabic words.

**Arabic-side ranking needs its own validation.** Lexical scoring behaves differently under Arabic morphology, so the BM25 arm uses an Arabic-aware text-search configuration and the whole pipeline is scored separately per language in §10.13's harness. A pipeline validated only in English is not validated for a product where both languages are equal (§22.1). **[DERIVED — §22.1; EVIDENCE — synthesis §2.10]**

### 10.6 Explicit per-turn scope control

A student can narrow a single turn to a specific source — a Library item, an upload, or the declared course context — via an @-mention or an attach-scoped picker. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §6.7]** A turn can also be about one catalogue course, picked in the composer or set by the conversation it is filed under (§32.127).

Two constraints the API shape must respect:

1. **It never exposes the silo mechanism.** The scope parameter accepts *visible object identifiers* — a Library item id, an attachment id, or the token `course_context` — and never a retrieval tier. **[DECIDED]**
2. **It does not replace automatic scoping**, which stays the default for any unscoped turn. **[DECIDED]**

Wire shape: `scope: {kind: "library_item"|"attachment"|"document"|"course"|"course_context", ids: [...]}` on the message-create request, at most 50 ids (`chat.schemas.MAX_SCOPE_IDS`; `422` beyond), exactly one for `course`; absent means automatic — or, in a conversation filed under a course, that course.

**A file the student names is all the turn answers from** (`Scope.names_files`). A Library item or an upload is searched whatever the classification said, and no relevance floor is held over it: the floor decides when to look elsewhere, and there is nowhere else to look. The outside rungs are recorded `scope_excluded`.

**A course is context, not a list of sources.** It narrows only the student's own rung, to the Library items they filed under it; the books are ranked for the course's university, the course's names and code are searched for beside the question (not in the paper indexes, §10.7.3), which alone weighs a match, and the model is told which course the conversation is about (`inference.context.Profile.course`). What earlier answers cited and earlier conversations stay in reach (`Scope.names_sources`), and in a shared thread it brings none of the student's files. The first turn that picks a course files the student's own unfiled conversation under it. An edit or a regeneration carries its original's scope and takes none of its own (§7.3).

**A Writer document is read, not searched** (§32.132). A `document` scope names the student's own Writer documents: their text is attached to that turn as it stands when it is sent, on that turn alone, and the corpus is not searched for it. In a conversation others read, the answer is still theirs to see; the document is not.

**What a scope may name is checked when the turn is submitted** (`knowledge.scope.unavailable_scope_ids`, from `conductor.submit`): a Library item the student can use and has not removed (§16.1), or an attachment that is **the student's own upload**, wherever it was attached — the tenant the owned rung retrieves it under, so another student's file could only ever answer from nothing. It is not narrowed to the thread's files: the reader opens a new conversation scoped to the file it shows. A course must be one the catalogue holds, and a Writer document must be the student's own and not deleted. Anything else is `422 scope_unavailable` with `details.ids` echoing only the client's unusable values, one answer for every reason; nothing is stored. A file still being read is accepted, and retrieval finds nothing in it until it has been. **[DERIVED — lead under delegation, 2026-12-14]**

### 10.7 Academic source stack and credibility

**Source stack for MVP: free / open-access only.** PubMed / PMC (Open Access subset), arXiv, Springer Nature's free tier, Crossref and DOAJ — all usable today with no licensing negotiation. Elicit was named alongside these until removed as a dependency and a candidate, 2026-09-18 (§10.8). **[DECIDED — `EULEN_UX_BLUEPRINT.md` §12.7]**

| Source | Status |
|---|---|
| Crossref | **In MVP and consulted** — asked in English for every question (§10.7.3). |
| **CORE, Semantic Scholar** | **Best-effort enrichment above the baseline, built and off until named (2026-10-01).** Asked beside the plan that ships and waited for only a bounded grace after it; whatever happens to them the page is the baseline's. They raise the sealed-set page by +0.123 (Arabic) and +0.106 (English) where both answer, and they are switched on by naming them in `RETRIEVAL_ENRICHMENT_PROVIDERS` — never by a key — once the vendors' terms are settled (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §15; §10.7.3). **[DECIDED — founders, 2026-10-01; EVIDENCE — `eval/launch/free-stack-v3/enrichment-confirm.json`]** |
| arXiv, Springer free tier, DOAJ | **In the stack, parked (2026-09-30).** Built, registered and tested, and not consulted by any plan: each was tried beside the plan that ships and none improved it (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §13.4). Re-admitting one is a plan-table edit plus a measurement. **[DECIDED — C4 close-out under the founders' delegation, 2026-09-30; EVIDENCE — `eval/launch/free-stack-v2/decision.json`, `eval/launch/free-stack-v3/decision-confirm.json`]** |
| **PubMed/PMC OA** | **Built, registered, and not consulted by any plan.** The stack entry is unchanged — the OA corpus and its licence position are still what §10.7 chose — but *participation* is the plan table's decision, and this surface's measured participation is negative: its English page slots carried works graded relevant at 0.11, against OpenAlex's 0.35 and Crossref's 0.69, and removing it raises English nDCG@10 by +0.0861 [+0.0562, +0.1183] (`eval/launch/free_stack_production.json`). It stays in the stack for the per-query topic route that would re-enter it, which has to be measured before it exists. **[DECIDED — founder instruction, 2026-09-27]** |
| **OpenAlex** | **In MVP and consulted**, added 2026-08-21 — the broadest surface found in either language (§10.7.1), asked in English for every question and once more in Arabic for an Arabic question, and a source of citation counts for the credibility re-ranking below. **Not free at production volume**: metered since Feb 2026 at $1/1,000 searches, so it is a real cost line (§18.9 Group F) with a self-hosted-snapshot alternative (§10.7.2) |
| Scopus, IEEE Xplore, ScienceDirect | **Named future options** — each requires a paid/negotiated commercial licence. Not silently dropped. |
| e-Marefa, Shamaa, Arcif | **Named future options** — the Arabic-specialist indexes; subscription or negotiated access, no public API found (§10.7.1) |
| **JSTOR** | **Excluded outright, not deferred.** Its terms explicitly prohibit using its data "to build, train, fine-tune, or otherwise enhance the output of any LLM" — a hard legal blocker, not a cost question. |
| Semantic Scholar | **Access risk, flagged; a key is held and the provider is built as best-effort enrichment, off until named (2026-10-01).** Its gateway refuses a measured 27–50 % of keyed requests whatever their spacing, so availability is 0.58 at the first attempt and 0.886 within three, which is why it is enrichment and not baseline. **Two published licence texts disagree on commercial use** (the older one limits use to non-commercial research and education); it may be terminated at will; attribution is required. No ranking signal may hard-depend on it, and it is switched on only after written confirmation from Ai2 (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §15.6). |

**[DECIDED / EVIDENCE — `EULEN_UX_BLUEPRINT.md` §12.7; `ACADEMIC_SOURCE_RESEARCH.md` Parts 2–3]**

**Credibility is a heuristic proxy, deliberately — not a paid subscription and not an accepted gap.** No free, API-accessible predatory-journal blocklist exists (Beall's List is defunct; Cabells, the main paid successor, has no confirmed API). What Eulen builds instead, all free and live: **DOAJ membership as a positive legitimacy signal**, **Crossref's Retraction Watch database for retraction exclusion**, and **citation-count / recency ordering of ties**. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §12.7]**

**The signals refine the external rungs' order; they are never a term in it.** `ranking.blend` folds its own quality signals into a `[0, 1]` score because the corpus arms are normalised onto that scale. The academic rung's relevance score is a reciprocal-rank sum of about `1/60` (`fusion.py`) — not a relevance figure on `[0, 1]` — so nothing is added to it: `candidate_ranking.rank` orders by relevance first and lets these signals order the passages whose relevance scores are **identical**, which is the one place the spine genuinely cannot choose. The earlier additive form added a `[0, 1]` number to a `1/60` one; that is a unit error, and its consequence was measured — the page became credibility-first, and because `source_records` is not part of any recorded campaign, the order a student saw could not be replayed from the evidence at all. **The v2 campaign closes that (C4):** it records the signals each provider reported for every work it returned, and `tools/free_stack_data.Replay` reproduces the order a student sees from the record — `fusion.fuse`, the language check, the retraction exclusion and `credibility.adjustment`, over a cold `source_records` — asserted equal to `candidate_ranking.rank` on Postgres (`tests/tools/test_free_stack_replay.py`) rather than the earlier best/worst-case envelope. As a refinement the order is a function of the retrieved evidence, which is what makes it measurable: `tools/free_stack_production.py` reports it, and bounds the refinement's metric effect by computing the best and worst order over every exact tie. **[EVIDENCE — `eval/launch/free_stack_production.json`; found and fixed 2026-09-27]**

Implementation: `source_records` is populated on first encounter with a DOI and refreshed on a schedule. **Retracted sources are excluded from grounding entirely, not merely down-ranked** — the stricter posture, matching the reference implementation the research validated. Retraction status is refreshed by a scheduled job against Crossref's `update-type:retraction` filter, so a source that becomes retracted after being cited stops being cited going forward. **[DERIVED + ARCHITECTURE — §32.40]**

### 10.7.1 Arabic academic sources — searched, and partially resolved

`EULEN_UX_BLUEPRINT.md` §12.7 recorded that "no Arabic-language academic source with genuine public API access was found." **A targeted search was commissioned on 2026-08-21 and that finding is now too pessimistic as stated.** A usable free surface exists — not as an Arabic-specialist index, but as language-filtered access to two sources already in Eulen's decided stack. Both were verified by live API call, not from documentation. **[DECIDED — founder directed the search, 2026-08-21; EVIDENCE — verified 2026-08-21]**

| Source | Arabic surface | Verified | Access |
|---|---|---|---|
| **DOAJ** | `bibjson.language:ar` returns **624 Arabic-language open-access journals**; `bibjson.journal.language:ar` on the articles endpoint returns **227,968 articles** | Live call, 2026-08-21 | Free, **no API key**, 2 requests/second with a burst of five |
| **OpenAlex** | `filter=language:ar` returns **822,171 works**, of which **401,533 carry an abstract** | Live call, 2026-08-21 | **Metered since Feb 2026** — key mandatory for production, $1/day free per key, search billed at **$1 per 1,000 calls**; ID/DOI lookup free; **full dataset still free to bulk-download** |

**Both carry precision limits that must be handled in code rather than trusted.**

- **OpenAlex's `language` field is auto-detected**, by running `langdetect` over the abstract, or the title where no abstract exists. It is demonstrably noisy: **both records sampled at random from `language:ar` during verification were English-language false positives** — one titled "ggplot2", one a 2006 paper on electrical impedance tomography. A peer-reviewed assessment of OpenAlex's linguistic metadata (arXiv:2409.10633, manual validation of 6,836 articles) concludes the metadata "is not always accurate," overestimating English and underestimating other languages.
- **DOAJ's article-level filter is the *journal's* declared language, not the article's.** The first sampled article from an Arabic-designated journal was written in Indonesian. The journal-level signal is reliable; the article-level one is a proxy.

**Eulen resolves language itself — and does not drop on it.** Every candidate's language is read from its own title and abstract (`eulen/knowledge/external/language.py`, a script-ratio measure) before it is ranked; a work whose provider label disagrees with its text is relabelled, kept, and counted in the `language_corrections` log field. **Amended 2026-09-30.** This paragraph originally said a candidate failing the check was *dropped from the Arabic result set*. The held-out campaign measured that decision: applied to an Arabic question it removed every English paper — most of the strongest scholarship — and cost the plan 0.146 nDCG@10 against the stack it replaced (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §12, §13.1). **The student's language must not constrain the retrieval language or the source language**: §10.7.3 states the plan that replaced it. **[DECIDED — C4 close-out under the founders' delegation, 2026-09-30; EVIDENCE — `eval/launch/free-stack-v2/decision.json`]**

**Specialist Arabic databases remain out of reach on the same terms as Scopus and IEEE.** e-Marefa (~7M records), Shamaa (Arab educational research, free to read), and Arcif (the Arab citation index) are all subscription or negotiated-access, and **no public API was found for any of them**. They are named future options, not silently dropped — the same treatment §10.7 gives the paid English-language indexes.

**What remains genuinely open** is narrower than the blueprint recorded: not "no Arabic academic source exists," but **"no Arabic-*specialist* index is reachable without a negotiated licence, and the free path's language metadata requires local verification."** §33 carries it in that form.

### 10.7.2 OpenAlex is metered, and the bulk snapshot is the alternative

**Correction of record.** An earlier draft of §10.7.1 described OpenAlex as free and key-less on the strength of a live keyless call. That call succeeded, but it is not the supported production route: **OpenAlex introduced usage-based pricing in February 2026** — an API key is mandatory for production use, each key carries **$1/day of free usage**, and **search is billed at $1 per 1,000 calls**. Lookup of a single work by DOI or ID is free, and **the full ~480M-work dataset remains free to bulk-download**. `ACADEMIC_SOURCE_RESEARCH.md` §3.12 had this correct; the live call misled. **[EVIDENCE — verified 2026-08-21]**

Two consequences:

1. **OpenAlex search is a metered cost line**, belonging to §18.9's Group F, not a free source. At the router's expected invocation rate it is small in absolute terms, but it is not zero and it scales with users.
2. **The bulk snapshot is a genuine architectural alternative**, and an unusually good fit here. Eulen already runs Postgres with the ingestion infrastructure to load a large corpus, already needs `language` filtering that the hosted API charges per query for, and already resolves language locally (§10.7.1) rather than trusting the upstream flag. Loading an OpenAlex snapshot into the existing index would convert a recurring per-search fee into a periodic bulk-refresh job, and would let the language resolution run **once at ingestion instead of once per query.**

**Settled 2026-09-10.** The router's real invocation rate is **0.88 academic consultations per turn** (187/212, counted), so the $1/day allowance covers about **34,500 turns a month** and the bulk snapshot cannot win on cost at launch volume. **Stay on the metered API; do not build the snapshot** (`eval/launch/openalex_metered_vs_snapshot.json`, §33.1 item 9).

### 10.7.3 The retrieval plan is the same for every question language

**[DECIDED — C4 close-out under the founders' delegation, 2026-09-30; EVIDENCE — `eval/launch/free-stack-v2/decision.json`, design frozen in `eval/papers/FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md`]** The student's language decides how Eulen *understands* the question and how it *answers*. It does not decide what language the sources are in. The router (§9) produces an English representation of the question (`retrieval_terms`, `retrieval_phrases`); the academic rung asks **OpenAlex and Crossref in English** whatever language the question was written in, retrieves the best papers wherever they are written, and the answer is written in the student's language (§22.2). An Arabic question additionally asks **OpenAlex once more, in Arabic** — not because Arabic questions need Arabic papers, but because that surface finds regional work the English representation does not reach; it is the whole plan when the router produced no English terms. The plan table is `eulen/knowledge/external/plans.py`; a test holds it to `decision.json`, so the table cannot drift from the measurement.

**It was chosen by a rule fixed before scoring:** among the configurations statistically non-inferior (δ = 0.02) to the best on the reranked page — the page a student sees — the one with the fewest sources, cross-validated leave-one-discipline-out. On the 100 held-out Arabic questions it scores nDCG@10 **0.437** against 0.233 for the plan it replaced on the fused page, and **0.657** against 0.468 on the reranked page (+0.189 [+0.140, +0.238]); English students improve too (+0.038 [+0.017, +0.061] reranked). The reranker's query is the student's own question: the English representation measured no better.

**What is searched for is the question's subject (2026-12-25).** OpenAlex is first asked for the works that hold *every* word and phrase of the plan, so one that is not the subject's costs all of them. Such were the words of someone asking ("could you help me understand", "شو", "بدي"), the commonest of which are now left out in both languages; a phrase made of one clause's last word and the next one's first, or of the question's and the router's topic, now a line of its own and the first one, so that a long message cannot crowd it out; and in a course its two names and its code, now left to the library, the web and a paper being read. Asked of Europe PMC that way, "Could you help me understand the krebs cycle" matched no work; its subject alone matches 24,569. The other way round, a word that reads like asking is now kept where a name begins or ends with it ("common law", "the greenhouse effect", "صحة عامة"), and left out as before where it asks ("asthma common triggers", "caffeine effect on sleep"); and in the router's English terms, otherwise asked word by word, so is the name a letter or a number belongs to ("vitamin D", "type 2 diabetes"). In the campaign that chose this plan the first search found something for 26 of the 34 English questions whose topic made such a phrase, and for 161 of the other 166. Which indexes are asked, and how often, is unchanged but for two cases: a question of one word may now get a second search, as any other does, where the first finds nothing, and a message with nothing to search for in an index's language is not sent to it. How much better the page a student sees becomes is not measured: that takes a judged run.

**A message too long for one search is asked by its own words that the router used too (§32.148).** A plan holds eight words, and a long message's first eight are as often what the student is writing for as what they ask. So of a message with more than eight, only the words that are also in the router's topic or its English terms are searched for; where fewer than two are, it is searched for as before. Measured on Europe PMC with the recorded questions of the campaign set in five long messages (`eval/papers/long-messages.json`), the works graded relevant among the first ten went from 0.13 a question to 0.67, against 0.70 for the question asked alone; 42 of 43 papers whose long title was pasted are still found, and all 43 were. An Arabic message shares words only with a topic the router named; its English search never used its own words and is unchanged. The page a student sees was not graded.

**No provider is sacred.** DOAJ, arXiv, Springer and PubMed were each added to the plan that ships and none improved it (DOAJ-in-Arabic, PubMed and Springer lowered it); arXiv and PubMed also fail the operational gates (first-attempt availability ≥ 0.90; p90 ≤ 4 s). They are *parked*: built and tested, not consulted. A provider that is inferior, unreliable, slow or redundant leaves the plan; one provider would be acceptable if it were the best in production.

**Best-effort enrichment sits above the baseline (2026-10-01).** `plans.ENRICHMENT` names CORE and Semantic Scholar — good, but failing the availability gate (0.875 and 0.858 against 0.90) — as a second tier. They are asked at the same instant as the baseline and the rung waits for them only `retrieval_enrichment_grace_seconds` (default 0.5 s, the point the pre-registered rule chose) *after the baseline has finished*; a provider still running then is cancelled and is not a vendor failure. A provider contributes **all or nothing** (its English and, for an Arabic question, Arabic lists), so the page is always the page of one of four measured arrival states, and with nothing delivered it is the baseline's exactly — a property the tests hold candidate for candidate. Enrichment is asked for interactive turns only and is never the plan by itself, and a deployment names none by default: a credential's presence is not consent, and the terms are the founders' to settle (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §15.6). **A rerank depth per language** is a setting (`retrieval_rerank_candidates_arabic`); the measurement did not establish 80 for Arabic, so both stay at 40. **[DECIDED — founders, 2026-10-01; EVIDENCE — `eval/launch/free-stack-v3/enrichment-confirm.json`, frozen design `eval/papers/FREE_STACK_ENRICHMENT_PREREGISTRATION.md`]**

**Operations.** OpenAlex is the capacity constraint: metered at $0.001 a search, its daily allowance is a setting (`openalex_daily_search_calls`, default 900), the pacer paces to it, and a turn that would exceed it skips OpenAlex and logs `academic_paced_out`. Full participation at 10,000 turns a day would cost ≈ $12.83 a day; raising the allowance is a budget decision, not an engineering one (`OPERATIONS.md`).

**The hard rule that travels with this, per founder decision:** a non-academic source is **never** presented or represented as an academic one. Where Eulen falls back to general web results for an Arabic query because the academic path returned nothing, the response must say so — §10.11's capability states carry the distinction, and no copy may blur it. **[DECIDED — founder, 2026-08-21]**

### 10.8 Elicit — removed

**Elicit is no longer a dependency, a source or a candidate. [DECIDED — founder, 2026-09-18]** It never answered the Enterprise-plan enquiry; its remaining commercial plans do not meet Eulen's production requirements, and there is no usable free API plan. §10.1.1's hierarchy no longer lists it, §33.2 item 1 is closed, and **nothing anywhere may hold an item open pending Elicit**.

**This section is kept rather than deleted, because two of its rulings outlived the vendor and are load-bearing elsewhere:**

- **A vendor's synthesis layer is never called, whatever the vendor.** `POST /sessions/reports` and the Research Agent were excluded because synthesis on those paths is unavoidable and would put an un-inspectable, un-attributable narrative layer inside a product whose entire trust architecture is citation grounding (§32.41). **The same ruling excludes Exa's `/answer` and Exa Agent**, which §33.1 item 6 confirmed produce fluent, cited prose — and which are therefore out of scope for Eulen no matter how good that prose is.
- **Abstract-only material stays abstract-only, visibly.** Elicit's `Paper` schema had no `fullText` field, so §10.12 verifies quotes against the abstract span actually retrieved rather than an assumed full text. That rule now binds every source: item 6 measured Firecrawl's `read_paper` returning an empty passage list on 81% of papers and Exa returning no abstract at all for the results it has not resolved to a library entity. **The grounding UX must never imply full-text access it does not have** — a constraint that got *more* important when the vendor it was written for left.
- **Framing constraint that binds generated copy, unchanged:** an independent peer-reviewed replication found Elicit's real-world search sensitivity averaging ~39.5% against marketed ~95–97%. The lesson generalises and stands: Eulen's copy and prompts present grounded answers as **well-evidenced, never exhaustive or comprehensive.** **[EVIDENCE — `EULEN_COMPETITIVE_LANDSCAPE.md` point 7]**

**The dead code is removed**, in a change of its own rather than inside an evaluation: `eulen/knowledge/external/providers/elicit.py`, the `elicit_api_key` setting, its `pacing.POLICIES` row, and every wiring point, illustrative reference and stale test are gone (§33.2 item 1). The Deep Research credit weight that amortised the seat went with the fixed-dollar credit on 2026-09-27: a run is now charged the exact cost of its calls (§12.5), and §33.2 item 2 is closed.

<details><summary>What Elicit was, for the record</summary>

**The actual Elicit product** (elicit.org / elicit.com), not an internally built analog. **[DECIDED — §4.4.1, superseded 2026-09-18]**

Eulen calls only Elicit's **verified raw-retrieval path**: `POST /search/papers` and `POST /search/trials`, which return structured metadata and abstracts with **no LLM-generated field anywhere in either response schema** — verified against Elicit's own OpenAPI JSON, not just prose docs. This lets Eulen's own model reason over Elicit-retrieved material without double-processing through Elicit's synthesis layer. **[EVIDENCE — `ACADEMIC_SOURCE_RESEARCH.md` §1.1, §1.2, §1.9]**

`POST /sessions/reports` and the Research Agent (`/sessions/agents`) have **no raw-only mode** and are therefore **not used**: synthesis on those paths is unavoidable and would put an un-inspectable, un-attributable narrative layer inside a product whose entire trust architecture is citation grounding. **[EVIDENCE + ARCHITECTURE — §32.41]**

**Full paper text is not available in the general case** — the `Paper` schema has no `fullText` field; access is abstract-only unless the item is open-access. **The grounding UX must never imply full-text access it does not have**, and the citation enforcer (§10.12) therefore verifies quotes against the abstract span actually retrieved, never against an assumed full text. **[EVIDENCE + DERIVED — `ACADEMIC_SOURCE_RESEARCH.md` §1.9; `EULEN_UX_BLUEPRINT.md` §12.7]**

**Framing constraint that binds generated copy:** an independent peer-reviewed replication found Elicit's real-world search sensitivity averaging ~39.5% against marketed ~95–97%. Eulen's copy and prompts must present grounded answers as **well-evidenced, never exhaustive or comprehensive.** **[EVIDENCE — `EULEN_COMPETITIVE_LANDSCAPE.md` point 7]**

**Cost note.** Elicit was sold as a flat monthly seat, not per call, and the Deep Research weight that amortised it over an assumed call volume was the most assumption-laden number the peg-era credit model had. Both are gone: Elicit on 2026-09-18, the weight on 2026-09-27, when every action began to be charged its exact catalogued cost (§18.3). **[EVIDENCE — `EULEN_UNIT_ECONOMICS.md` §2.2]**

</details>

### 10.9 Firecrawl and web search

**Firecrawl** is native, non-toggleable infrastructure (§4.10.1), used through its **hosted API only**. Self-hosting is architecturally excluded: the Firecrawl SDK is MIT but **the server itself is AGPL-3.0**, so self-hosting raises AGPL §13 network-use questions. Calling the hosted API carries no such obligation. **[EVIDENCE + ARCHITECTURE — synthesis §2.8; §32.42]**

Endpoints used, as the code stands (reconciled 2026-10-10): `/scrape` — asked for **raw HTML**, never markdown, so that §21.4's sanitiser sees the markup — with `changeTracking` on every rung-2 fetch and a capped PDF parser; and the research endpoints `search_papers` / `read_paper` for the paper rung (below). `/search`, `/map` and `/parse` are **not used**: web discovery is Brave/Tavily, monitoring fetches down the ladder, and the unused wrappers were removed rather than kept as a vendor surface nothing exercised. The earlier statement of this paragraph listed all three and described `/scrape` as markdown extraction, which was never what shipped. **[EVIDENCE — `ACADEMIC_SOURCE_RESEARCH.md` §4.1; code `eulen/knowledge/external/firecrawl.py`]**

**`read_paper` / `search_papers` — redesigned. The rung is abstract-level with passage enrichment, not passage-only.** `read_paper(id, question, k)` is documented to return *the passages inside a paper that answer a specific question* over an index of ~43M abstracts, and §6.2's passage requirement is why it was adopted. **§33.1 item 6 measured it on 2026-09-18 and found the passage list empty on 81% of the papers Eulen asks about** — passages exist only where a parsed full text does, which in practice means arXiv-shaped records; a PubMed or PMC record returns `passages: []`. The rung kept nothing but passages, so it went `EMPTY` on **roughly two turns in three that reached it** (English 0.36 rung yield, Arabic 0.34 with the then-standing `ABSENT` short-circuit bypassed) — discarding, on every one of those turns, the title, abstract and identity `search_papers` had already returned for free. **Fixed the same day the measurement was made.** `search_papers`'s own result — title, abstract, a DOI or other scheme-prefixed identity — is now first-class abstract-level evidence for every paper it finds, identified as §10.7's stack identifies one: by its DOI, an arXiv id being one, so a paper Firecrawl and, say, OpenAlex both surface is one paper, not two. A paper the index names by PMID or PMCID alone is stored under its DOI too once any provider has named it both ways, and under that identifier until then. `candidate_ranking.py`, shared with rung 3, asks the retraction record by every identifier a paper carries, so a flagged paper is excluded whichever rung found it, on the same condition. `read_paper` still runs for the top few hits (`MAX_PAPERS_READ`, unchanged — it remains the expensive per-paper call) and, where it finds a passage, that passage is separate evidence about the same paper, labelled `"a passage from an academic paper"` against the abstract's `"the abstract of an academic paper"` — never merged, so §10.8's generalised rule against implying full-text access that was not retrieved holds for both. **The missing-locator gap is also closed**: a DOI (an arXiv id is one), PMID or PMCID now resolves to its registry's own address (`https://doi.org/…`, PubMed, PMC), where before the rung returned identifiers with nowhere for a student to click through to. **The blanket Arabic `ABSENT` is gone.** §10.9 still records — unchanged — that this index has no Arabic coverage, but that is now established per turn by the same re-verification rung 3 already applies to its own mostly-English providers, rather than assumed before any call was made; an index with nothing in the requested language now produces candidates that fail verification, which is `EMPTY`, the same state rung 3 already reports for the identical problem. Coverage is otherwise unchanged: ~90% biomedical/life-sciences plus arXiv, the wrong shape for law, business, humanities and education. **Its disposition is settled in §33.1 item 6; it is no longer described relative to Elicit, which is removed as a dependency and as a candidate (founder, 2026-09-18).** **[EVIDENCE — synthesis §2.11; measured `eval/launch/exa_vs_firecrawl.json`; redesigned `eulen/knowledge/external/papers.py`]**

**Web search** is the one user-toggleable capability. Providers, in the order discovery asks them: **DeepSeek's Search API, then Brave, then Tavily**, behind one internal `WebSearch` protocol; the first that returns results ends discovery. DeepSeek's answers over the chat account and bills only a search that returns results; Brave comes before Tavily on the bilingual measurement's Arabic discovery p95 (728 ms against 4,531 ms) (§32.11, §33.1 item 7). **[DECIDED — founder, 2026-12-15; EVIDENCE — `eval/launch/websearch_provider.json`, `eval/launch/deepseek_api_contract.json`; §32.11]**

**Fetch escalation ladder.** Cost per document differs by roughly two orders of magnitude across fetch tiers, so the ladder is explicit rather than implicit: `curl-cffi` (TLS impersonation, cheapest, pinned to the validated addresses, ignoring proxy environment variables, decoding a body the way a browser does, and **reading a PDF's text layer itself**) → Firecrawl hosted (JS rendering, anti-bot handling and the only PDF *OCR*) → a hosted browser, which is a **second renderer** reached when rung 2 gave nothing acceptable — it loads the URL and returns the DOM, and does not click, fill or paginate; the earlier description of it as the rung for "interaction" described a capability the code never had. Rung 3 is dormant until `BROWSER_CDP_URL` is set and `hosted_browser` is priced. **What escalates is a defined signal** — a refusal or overload, a challenge, a page the pipeline made no document of after *both* extraction passes (the outcome, not a count of characters in the markup), or a **PDF that is mostly scan** — and what does not is a response that is not a page (an error status, JSON, an image): rendering does not make those readable, and neither does it help a page that has some text but less than rendering might find (measured: that escalation is useful for 23–36% of the pages it spends a credit on, §32.82). A PDF with a text layer is read by Eulen itself; one without goes to rung 2 only; a browser is never handed one. `browser-use`-style per-step LLM-driven browsing is rejected for MVP as the most expensive possible way to read a known URL. **[EVIDENCE + ARCHITECTURE — synthesis §4.2, §5.12; §32.43, revised §32.80, §32.82]**

**Extraction pipeline order is fixed** and every externally fetched byte passes through all of it:

```
fetch → anti-bot / block gate (§21.4) → is it a page? (status and body type) → sanitise (§21.4) → trafilatura.extract → chunk
```

`trafilatura` measures F-score 0.924 / precision 0.906 on a 990-document benchmark; the difference against naive tag-stripping is navigation, cookie banners, related-article rails and footers — plausibly 40–70% of a fetched article's tokens, every one of which would otherwise compete against retrieval and memory inside the same 256K budget. This is the cheapest token lever identified anywhere in the research. **[EVIDENCE — synthesis §2.5]**

### 10.10 Scraped-content cache

Firecrawl-sourced content is **cached and stored for reuse across users** — a shared cache, not fetch-per-user-per-query. **[DECIDED — §4.10.2]**

`web_cache` is keyed by the hash of the URL that was asked for, whether or not it redirects, and stores extracted text plus a content hash. Freshness is handled by **Firecrawl's own `changeTracking`** where Firecrawl fetched the page, and by the local content hash everywhere else: it returns `New | Same | Changed | Removed` per URL, with snapshots that persist indefinitely, at no extra credit cost for basic and git-diff modes. A `Same` result refreshes the TTL without re-extracting; `Changed` re-extracts and re-chunks. **`Removed` marks the entry unusable for grounding, surfaced honestly rather than served stale — for a bounded time.** Until 2026-10-10 a removal was permanent and shared: the row was returned before its expiry was read, the search rung skipped any row that was not usable, and nothing swept or rewrote it, so one transient `404` withdrew a page from every student for good. A removal is now a fact about a moment (`cache.GONE_TTL`, six hours): inside it the row is returned so the caller can say the page is gone; past it the row is an ordinary miss and the next fetch decides; a fetch that finds the page again clears the verdict. It is recorded only by an honest `404` or `410` on a page the cache already holds — an error page is never extracted into a document at all (§21.4) — and a row written before the change lapses at once, bounded by its own `fetched_at`. **[DECIDED — §4.10.2; revised 2026-10-10, §32.80; EVIDENCE — `ACADEMIC_SOURCE_RESEARCH.md` §4.1c]**

The cache is **content-scoped, never user-scoped**: nothing user-identifying is stored in it, so cross-user sharing leaks nothing.

### 10.11 Capability states: "configuration is not availability"

When a retrieval source returns nothing, **"no such silo exists for this university," "the silo exists but is empty," "the silo has content but nothing matched," and "the retrieval service errored" are four different truths.** Collapsing them into "I couldn't find anything" is exactly the ungrounded-confidence failure `EULEN_UX_BLUEPRINT.md` §6.2 forbids, relocated one layer down where nobody is watching. **[EVIDENCE + ARCHITECTURE — synthesis §2.12; §32.44]**

Every source therefore returns an explicit state, recorded on `retrieval_events`:

| State | Meaning |
|---|---|
| `ok` | Consulted, returned results |
| `empty` | Consulted, genuinely nothing matched |
| `absent` | The scope does not exist (no silo for this university/major) |
| `error` | The source failed or timed out |
| `not_checked` | Deliberately not consulted this turn (e.g. web search disabled, the router did not select it, the student named the file to answer from, or a rung's own provider plan selected nobody — `no_provider_selected`, never `empty`) |

The generation layer receives these states and the response distinguishes them. **`error` must never be presented as `empty`** — telling a student "I couldn't find this in your course material" when OpenAlex timed out is a false statement about their coursework. The exact copy for each state is `EULEN_VOICE.md`'s to specify; the distinction is this backend's to preserve.

**Never claim availability on the strength of configuration alone.** A configured-but-unprobed source reports `not_checked`, never `ok`.

### 10.12 Citation enforcement

**This is where `EULEN_UX_BLUEPRINT.md` §6.2's promise stops being a prompt and becomes a guarantee.**

Every quoted span in a generated answer is checked, **in code**, before the answer is finalized:

1. The quote must be a **literal substring** of the chunk it cites.
2. The cited page must fall within that chunk's recorded source span.
3. A violation is caught **before the student ever sees it** — the offending citation is stripped and the turn is regenerated once with a corrective trailing instruction that names each failed citation and why it failed (`citations.corrective`); a second violation degrades to an explicitly uncited answer rather than shipping a fabricated citation.

**Why the correction names what failed (2026-10-22).** The 13 gold answers the 2026-10-21 generation released uncited were replayed twice, with every verification recorded (25 turns):

- 18 passed first time;
- 5 were corrected by the retry;
- 2 were released uncited again, and in both the generic retry repeated the quotation that had failed.

One of those two quoted "peer-reviewed or preprint literature", the academic rung's own label, as passage 2. Of the 13 failed quotations, 11 appear in no passage the model was shown, and 2 are that label. The retry now lists each failed quotation with its passage number and the reason. The citation instruction, and the retry, now also say that the line above a passage (its kind of source, its title and page) describes it and is not quotable.

**What the check reads as the same words, and what the retry shows (2026-10-22).** A regeneration from `ea334e7`, stopped part-way so this could be fixed, still released about 6% of grounded turns uncited. Its withdrawn citations were near misses, not inventions: a right-to-left mark the source held between two words; one letter changed in a name ("البغبغاء" for "الببغاء"); an Arabic word in another spelling; Markdown emphasis written into a quotation; and, in two later replays, a quotation that matched its passage except for a curly apostrophe. Three changes followed, and the check is still a substring test:

- `text.comparable` drops characters that render as nothing (the soft hyphen, the bidirectional marks and controls, the zero-width space, the byte order mark). The zero-width joiner and non-joiner stay, because they change how letters join.
- `text.comparable` reads the typographic apostrophes (U+2018, U+2019, U+02BC) as `'` and the Unicode hyphens (U+2010, U+2011) as `-`. **[DECIDED — founder, 2026-10-22]** Shown its passage's exact words, the model wrote the keyboard apostrophe again, so no retry could pass. The dashes and the double quotation marks stay distinct: an en dash and a hyphen mean different things.
- For a quotation not in its passage, the retry is shown the run of the passage's words that reads most like it (`citations.closest`, a `difflib` ratio of at least 0.6), so it can copy them. Where the passage holds nothing close, the retry is told to state the claim without quotation marks or citation, or to leave it out.

`message_citations.verified` records the outcome per span, and the verification failure rate is a monitored metric (§25.3), because a rising rate is an early signal of a retrieval or prompt regression. Runtime cost is `str.__contains__` plus metadata the parse stage already produced. **[EVIDENCE + ARCHITECTURE — synthesis §2.1; §32.38]**

**A number no quotation carries is removed** (founder decision, 2026-10-23; `citations.strip_bare`). §6.2 promises "not a bare citation number": a number after a paraphrase names a passage without showing what in it was used, so a released answer keeps only the numbers that follow a verified quotation, and a quotation's number must be on the quotation's own line. Several numbers in one bracket go too, where each is one of the answer's passages (`[1, 3]`, `[2–5]`). A bracket that names no passage is the answer's own and stays: an interval, a year, an index (`a[1]`), whatever stands in code or a formula. **One exception, a numbered reference list's labels** **[DECIDED — founder, 2026-11-13, §32.112]**: a `[n]` that starts a line is kept where a verified quotation in the same answer carries `n` and the rest of the line names passage `n`'s title (case aside, since styles recase titles). A label for a passage the answer never quoted, on a line that names another source or none, or inside a sentence is removed like any bare number, leaving its words; an answer released uncited keeps no label at all. Nothing about the quotation check changes.

**Where each marker stands, and what it cites** (2026-12-05). A thread read returns, beside each message's `citations` (its verified rows, in `ordinal` order), `citation_markers`: one entry per citation marker in `content`, in order, with `start`/`end` — the half-open range of the bracket alone (`[2, p. 14]`, or a whole run `[2]–[5]`), in UTF-16 code units so a JavaScript client can slice `content` with them — and `citation_ids`, the `citations` ids that marker names, in its own number order. It is read from `content` when the message is read, by the parser verification uses (`citations.markers`), as `diagrams` is, so a client never reimplements the citation grammar. The rows are matched by the order the writers numbered them (`chat.service.citation_markers`): a chat turn writes a repeated (quotation, passage) span once, and a Deep Research report or a task's result writes one row per citation, so the verified rows line up either with every citation in the answer or with its distinct (quotation, number) pairs. Anything that does not line up exactly, including rows written before `ordinal` existed, yields no markers for that answer rather than a marker pointed at the wrong source. A reference list's labels and a bracket inside code or a formula are not markers; user messages and answers released uncited have none.

**A follow-up about a cited source has the source in front of it** (2026-12-11, §32.120). A passage is sent on the turn that found it and on no other, so "what dosage did that paper use?" one message later was answered from the answer, not from the paper. A turn now looks through what the conversation's last 20 answers cited and proved (`TurnRunner._cited`, `recall.evidence`), and takes back at most three passages: those the message is about, or, where it asks about the evidence itself, those the last cited answer rested on. They are read back as a new citation would be (`corpus.chunk_texts_readable`), so a source since removed stays removed, and a shared thread's turn reads only what belongs to no one student (§16.5.1). A turn the student scoped (§10.6) takes none. The answer is verified and buffered as any grounded answer is.

**When nothing grounds an answer**, Eulen says so plainly and offers the next real option (checking the web, if that capability is enabled) rather than answering ungrounded with the same confidence. That decision is already made; the backend's part is emitting the capability state (§10.11) that lets the response layer tell the truth about *why*. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §6.2]**

### 10.13 Retrieval evaluation harness

**No retrieval-quality evaluation harness of any kind is specified anywhere in Eulen's prior documents.** This is a real gap, and it is closed here because every tuning decision in §10.4 and §10.5 is otherwise unfalsifiable. **The harness ships; shipping without it and tuning by feel is not an available option.** **[DECIDED — founder, 2026-08-21; design is ARCHITECTURE — §32.45]**

The design problem is that the obvious implementation — run `ragas` with LLM-judge metrics over a large evaluation set on every pull request — is both slow and a recurring inference bill on the busiest path a team touches. **The harness is therefore two tiers with different costs, different cadences, and different blocking authority.**

**Tier 1 — deterministic, zero inference, blocks every merge.**

Retrieval is scored as retrieval, against a labelled gold set, with no model in the loop:

| Metric | What it catches |
|---|---|
| `recall@k` and `nDCG@k` against labelled relevant chunks | A chunking, embedding, boost or reranker change that loses the right passage |
| Silo-fallback correctness | A university+major query resolving to the global index when a specific silo existed |
| Citation-verifiability rate | The share of gold answers whose supporting quote is a literal substring of a retrieved chunk — the §10.12 guarantee, measured at the retrieval layer rather than after generation |
| Answerable-grounding and unanswerable-fallback rates at `retrieval_relevance_floor` | A scoring change that stops the floor rejecting incidental matches — the fallback to the academic and web rungs §10.1.1 depends on — or one that starts rejecting real ones. Measured over the same pairs with the labelled document excluded, which is the condition the floor exists for (the trailhead evaluation's F1 and Phase 2.1, 2026-10-18) |
| Capability-state correctness | `absent` vs `empty` vs `error` returned correctly against fixtures that force each condition (§10.11) |
| Per-language split on all of the above | An Arabic regression that an aggregate number would hide |

This tier runs in seconds, costs nothing per run, is fully deterministic, and is therefore safe to gate merges on.

**Tier 2 — LLM-judge, nightly and per release candidate, blocks releases only.**

`ragas` faithfulness, answer relevancy, and context precision/recall over a smaller sampled subset. It answers the question Tier 1 cannot — whether the *answer* is grounded in what was retrieved — and it is where the inference budget goes. It runs on a schedule and before a release, never per pull request.

**Tier 2 gates on how much was scored, not only on what the scores say. [DECIDED — founder, 2026-10-19]** A floor on a mean says nothing about how many samples it is the mean of, and a run in which nine judge calls in ten failed passed on the tenth. Each of the four metrics must therefore have scored at least **0.90 of the samples it can be asked about**, in each language independently, with the minimum held in the gold set's manifest beside the other Tier-2 floors (`tier2_min_coverage`); a missing or non-fractional minimum is a breach, as a missing floor is. An isolated judge failure remains tolerated and a non-finite score counts as a failure. A turn that retrieved nothing cannot be asked about on the three context metrics (`ragas` refuses it before any judge call), so it is left out of their denominator rather than counted against the judge; the report states both counts (`eligible` and `scored`), and the share of turns that retrieved nothing is gated on its own. **[DECIDED — founder, 2026-10-20]** Leaving those turns out of the denominator meant a run in which most retrievals came back empty passed on the few that did not (90 of 100 turns empty with every score above its floor was a pass), and every gold pair is answerable, so an empty retrieval here is a retrieval miss rather than a legitimate abstention. Each language must therefore have at least `tier2_min_retrieval` of its samples retrieve one passage or more (0.78, held in the manifest beside the other Tier-2 floors; a missing or non-fractional value is a breach, as is a run that does not record the count); the report states it as `retrieved`. It is set 0.10 beneath the lowest share across two fresh generations on the current pipeline (en 0.906 and 0.896, ar 0.886 and 0.905; `eval/launch/tier2_retrieval_share.json`), where the 2026-09-09 `answers.jsonl` held en 0.774, under the floor; that file has since been regenerated (next paragraph) and the floor did not move. It is Tier 2's counterpart of Tier 1's `answerable_grounding_rate`, which measures the lexical arm alone and cannot see the turn path.

**The 2026-10-20 regeneration, and what it found. [DECIDED — founder, 2026-10-20/21]** `eval/gold/v2/answers.jsonl` was regenerated from `e3b0858` in a pinned worktree (211 rows, no failed turn; `eval/gold/v2/validation/archive-2026-10-20/generation.json`). Its retrieval shares are en 0.896 and ar 0.905, so the 0.78 floor holds. The first generation, which fixed that floor, ran from a checkout whose branch moved during the run; the evidence file says so. Three results follow, and none of them moves a floor. (1) The Arabic judge's agreement on these answers is **0.6813**, under 0.70, against a second rater that is an AI model rather than a person. A pre-registered audit (`eval/gold/v2/validation/archive-2026-10-20/audit/`) did not void it, so `v2` carried no `judge_agreement.json` and Arabic Tier 2 was refused: nothing was certified for the Arabic judge on this generation, which is not a finding that the judge failed. The earlier 0.8688 is archived and not substituted. (2) The English Tier 2 run (`eval/launch/tier2_calibration_v2.json`; Arabic refused) scored `answer_relevancy` 0.626, `context_precision` 0.661, `context_recall` 0.716 and `faithfulness` 0.647, and breached one floor: **`context_recall` 0.716 under 0.72**. (3) Grounding no longer comes from the gold corpus. Of the grounded turns, the share whose retrieved passages contain the pair's own reference quote verbatim is en 0.463 and ar 0.032 (3 of 95), against 0.659 and 0.758 on the 2026-09-09 answers (`eval/launch/tier2_reference_in_context.json`); a first fresh generation showed the same fall. The retrieval-share gate passes while Arabic's context metrics have almost nothing to separate. The cause is not established: the `academic` rung supplied nearly every passage and the book library one per language. Whether the generation harness should consult the gold corpus is the founder's open decision; until it is made, no floor is recalibrated from these answers.

**The 2026-10-21 regeneration, and what it found. [DECIDED — founder, 2026-10-21]** The 2026-10-20 collapse had a cause, and the cause was found in the code rather than decided around. The router could veto the book library: it went unread on 179 of 211 turns. When it was read, relevance treated passages that had no vector as having scored zero, and the gold corpus had no vectors. That settles the open decision above: the internal rungs are always consulted (§10.2), relevance is judged on each candidate's own evidence (§10.5), and the harness embeds the gold corpus as ingestion leaves it. Abstracts are also cleaned of markup, and the rerank is bounded by what its rung has left (§10.5).

`answers.jsonl` was regenerated from `18b9827` in a pinned worktree (`eval/gold/v2/validation/archive-2026-10-21/generation.json`). It ran in two segments per language at the same commit, because the development Redis reached its request quota mid-run. None of the following moves a floor.

1. **Grounding comes from the gold corpus again.** The pair's reference quote is in the retrieved passages on 77 of 94 grounded English turns (0.819) and 75 of 100 Arabic (0.75), against 0.463 and 0.032 on the 2026-10-20 answers. The book library returned passages on 93 and 96 turns, against one per language before. The retrieval shares are en 0.887 and ar 0.952.
2. **English Tier 2 clears every floor** (`eval/launch/tier2_calibration_v3.json`). `context_recall` was 0.716 on the 2026-10-20 answers, under its 0.72 floor; it is now 0.883.

   | Metric | Score |
   | --- | --- |
   | `answer_relevancy` | 0.637 |
   | `context_precision` | 0.741 |
   | `context_recall` | 0.883 |
   | `faithfulness` | 0.697 |

3. **The Arabic judge's agreement on these answers is 0.7438 (119 of 160).** A pre-registered audit applied the founder's criteria from 2026-10-20 unchanged and found nothing that voids it: a second evaluator agreed at 0.9125, a self-repeat at 0.875, and the rubric review found no evaluator departure from the brief. So `judge_agreement.json` was written and Arabic Tier 2 was no longer refused (both archived with those answers on 2026-12-12, in `eval/gold/v2/validation/archive-2026-10-22/`). No Arabic Tier 2 run was made. The headline has three caveats (`eval/gold/v2/validation/archive-2026-10-22/audit/result.md`):
   - `answer_relevancy` (0.525) and `faithfulness` (0.60) agree under 0.70;
   - without the degenerate `context_precision`, the rate is 0.6917;
   - every rater is an AI model, so the "human-scored" wording is still unmet.
4. **Open, measured here and not fixed:**
   - The router classified 12 English and 4 Arabic gold questions as needing no retrieval. One of those English answers named a paper it was never given. Revising the routing instruction is the founder's follow-up of 2026-10-21.
   - Twice in Arabic the routing classification was cut off at its output bound.
   - The rerank timed out 12 times in English and 27 in Arabic; each time the fused order was kept.
   - Six English and eight Arabic answers were released uncited after the corrective regeneration. The harness's scratch database, which held why, is dropped after each run.
   - Tier 2's `retrieved_contexts` hold the passage text without the source label and title the model saw above it (`passages.render`). An answer that states them, as §22.4's disclosure rule asks, is therefore scored as making an unsupported claim. This is put to the founder.

**The 2026-10-22 regeneration, and what it found. [DECIDED — founder, 2026-10-22]** Each open item above was worked through, and `answers.jsonl` was regenerated from `9961d6f` in a pinned worktree: 211 rows, one uninterrupted process per language, no failed turn (`eval/gold/v2/validation/archive-2026-10-22/generation.json`). No floor moved.

1. **The open items, closed.**
   - **The router** retrieves for any subject, however short, and skips retrieval only for the conversation itself (§10.2). It carries its own 4,096-token output bound, and an answer cut off at it falls back to retrieving.
   - **Rerank timeouts** fell from 12 and 27 to 1 and 0. A slow request is hedged at 1.5 s, and a single candidate is not sent (§10.5).
   - **Answers released uncited** fell from 6 and 8 to 1 and 3 (§10.12). The retry names each failed quotation and shows the passage's closest words. The check reads invisible marks as nothing, the typographic apostrophe and hyphen as the keyboard ones, and a quotation's first letter in either case (founder, 2026-10-22). Which four answers were released is inferred, not recorded; three of the likeliest failed only on the first letter, which the check has accepted since `bc37ef4`, after this generation.
   - **The contexts Tier 2 judges** now carry the line the model read above each passage, then its text (`gold_answers.RecordingRunner.take`).
2. **More turns are grounded, and grounding still comes from the gold corpus.** Grounded turns rose from 94 to 105 in English and 100 to 104 in Arabic; the retrieval shares are 0.9906 and 0.9905. The reference quote is in the retrieved passages on 86 of 105 grounded English turns (0.819) and 76 of 104 Arabic (0.7308).
3. **The Arabic judge's agreement on these answers is 0.8125 (130 of 160).** The pre-registered audit fired no criterion: a second evaluator 0.95, a self-repeat 0.95, no evaluator departure from the brief (§32.45). A first judge pass was void because a provider overload left one judgment unscored; the evaluation tools' client now retries a transient failure six times.
4. **Tier 2 clears every floor in both languages** (`eval/launch/tier2_calibration_v4.json`, `tier2_calibration_v4_ar.json`), with coverage of 105 of 106 or better on every metric:

   | Metric | en | ar | 2026-10-21 en / ar |
   | --- | --- | --- | --- |
   | `answer_relevancy` | 0.597 | 0.715 | 0.637 / 0.740 |
   | `context_precision` | 0.740 | 0.868 | 0.741 / 0.851 |
   | `context_recall` | 0.867 | 0.825 | 0.883 / 0.854 |
   | `faithfulness` | 0.758 | 0.770 | 0.697 / 0.670 |

   `faithfulness` rose in both languages once the contexts carried the label line. `answer_relevancy` fell by 0.04 in English and 0.03 in Arabic, about one standard error of the difference; the Arabic figure is also the metric whose judge agreement is under 0.70.

**Re-measured on 2026-10-24, on the fitted relevancy grade.** Three things had changed since the list above:
- Answer relevancy became a graded judgment (§32.45).
- Its floor was re-derived to 0.63.
- en-100, ar-093, ar-094 and ar-101 were re-answered with verified citations (2026-10-23).

The Arabic judge's agreement on these answers is now **0.8438 (135 of 160)**, and every metric agrees at 0.70 or above. Tier 2 clears every floor in both languages (`eval/launch/tier2_calibration_v5.json`, `tier2_calibration_v5_ar.json`), with coverage of 103 of 104 or better on every metric:

| Metric | en | ar | Floor |
| --- | --- | --- | --- |
| `answer_relevancy` | 0.729 | 0.757 | 0.63 |
| `context_precision` | 0.747 | 0.803 | 0.56 |
| `context_recall` | 0.867 | 0.842 | 0.72 |
| `faithfulness` | 0.765 | 0.758 | 0.61 |

- **`answer_relevancy` cannot be compared with the 2026-10-22 figures.** It is a different instrument. A separate pass of the same grade over these answers measured 0.735 in English and 0.745 in Arabic.
- **The other three are the same judges on the same answers,** apart from the four re-answered. In English they move by under 0.01.
- **Arabic `context_precision` fell from 0.868 to 0.803, and the judge explains it.** Three re-answered rows can move a 104-answer mean by at most 0.029, and nothing that feeds this judge changed. Three passes of the same judge over the same 40 rated answers averaged 0.795, 0.807 and 0.885. A move of this size is within the judge's own pass-to-pass variation (§32.45).

**Evidence-based evaluation (2026-12-12).** Tier 1 measured retrieval and Tier 2 asked a judge about answers, but nothing checked the answers' evidence in code, nothing attached an uncertainty to a score, and nothing asked whether a sentence claims what the passage it cites says. §10.12 proves a quotation is in its passage; `agent/findings.py` says outright that whether the rest of the sentence is a fair reading "is not something a comparison of strings can show". Three additions close those gaps, each on the cadence its cost allows. Their floors were set by judgment on 2026-12-12, before the regenerated answers were measured, and are recorded with their reasons in `eval/gold/v2/validation/evidence-floors-preregistration.md`:

- **Tier 1 audits the recorded answers** (`tools/evaluation/evidence.py`, zero inference, every merge). Each answer in `answers.jsonl` is re-verified by `citations.verify` itself against the passages as the model read them. A citation that does not verify is a Tier-1 breach, because §10.12 says one never reaches a student, so no floor has to be chosen. `reference_cited` is the share of answers whose passages held the gold supporting quote that rested a verified citation on that passage. It is gated at `evidence_reference_cited` 0.70, and every answer that missed is named. `reference_retrieved`, the share of answers whose passages held the gold quote at all, is reported beside it and is not gated. The first is the measure `eval/launch/tier2_reference_in_context.json` recorded by hand. On the 2026-10-22 answers, the second, an omission no judge reading only the answer can see, was en 0.372 ± 0.103 and ar 0.605 ± 0.111 (95%), under the floor. Those answers also carried 922 bare numbers that `citations.strip_bare` removes before release, in 178 of 211 answers, because every row predated the 2026-10-23 rule. So Tier 2 had been judging answers that still carried markers a student no longer receives. **The answers were regenerated on 2026-12-12** by the CI dispatch `answer_generation` on the committed serving configuration (`eval/gold/v2/validation/generation.json`). On them, all 1,143 citations verify. The gold quote reached the model on en 106 of 106 and ar 92 of 105 turns. Of those, the answer cited it on en 0.859 ± 0.067 and ar 0.837 ± 0.076, so Tier 1 passes, and the fifteen answers per language that did not cite it are named. 57 bare numbers remain, in 35 answers. A later regeneration on the V4.1-Flash-1214 path stopped at 96 English answers and none in Arabic; it is kept in `eval/gold/v2/validation/partial-2026-12-16/` and is not what Tier 1 audits, because a gate over it would hold no Arabic evidence.
- **Two evidence judgments** (`tools/evaluation/claims.py`, `tools/evidence_judge.py`, the release cadence). The first is **citation alignment**. Each verified citation, with the sentence that carries it and the passage as the model read it, goes to the judge three times: `supported`, `unsupported`, or `unknown` as the way out. One judgment per citation is the only one Tier 2's faithfulness cannot make: faithfulness accepts a claim any retrieved passage supports, so a claim taken from passage 1 and cited to passage 2 passes. Reported per language: the mean share of supported trials, clustered by answer; the share supported in every trial; and claims that state a figure as their own stratum. A list of what was not supported is included for reading. The second is **claim support**, one per answer. Every factual claim the answer makes as a student receives it is classified against the citations in its own sentence, three times: `supported`, `partly`, `unsupported` or `uncited`. The answer's score is the share fully supported. It catches the claim with no citation at all, which a judgment made per citation cannot see. Both are gated: `claims_citation_alignment` 0.90 and `claims_claim_support` 0.80, with `tier2_min_coverage` held as Tier 2 holds it. **Arabic is refused until a human rater has validated both** (founder decision, 2026-12-12): `emit`, a person's verdicts, then `agree`, at 0.70 for each judgment, with neither side degenerate and Cohen's kappa reported. `agree` records no agreement from a rater not recorded as `human`. The obligation attaches to a judgment, and Tier 2's validation measured four other metrics; the founder's 2026-10-23 waiver of the human rater for Tier 2 does not extend to these.
- **Uncertainty** (`tools/evaluation/statistics.py`). Every Tier-2 mean, and every new measure, now carries its standard error and 95% interval. Claim-level measures are cluster-robust over answers, since several citations of one answer are not independent draws. Every gold pair has its own document, so an answer-level error is the ordinary one. Reports keep per-sample scores, so `retrieval_eval --compare` gives the paired difference between two runs, with its interval and the runs' correlation. That is the arithmetic the "about one standard error of the difference" above was done by hand. Intervals are reported, never gated: the Tier-2 floors are founder decisions against point estimates, and gating on an interval would change what each floor means.

**The gold set.** ~200–300 query/relevant-chunk pairs, **half English and half Arabic**, drawn from real course material rather than synthesised, versioned in the repository alongside the code, and grown when a production failure reveals a gap the set did not cover. Building it once is the real cost of this harness; running it is nearly free.

**The external academic stack has an evaluation record of its own, and a held-out split (C4, 2026-09-30).** Its 200 frozen queries, seven pre-registered contrasts, per-provider coverage, latency and credibility record, and the router measured inside its turn are in `eval/papers/FREE_STACK_HELDOUT_PREREGISTRATION.md` and `eval/launch/free-stack-v2/heldout.json`, regenerated from committed evidence by `tools.free_stack_report` and fingerprinted by `eval/papers/free-stack-v2/MANIFEST.json`. It is not part of Tier 1 or Tier 2: it spends provider quota and inference and is run when the plan changes, not per merge. Its result contradicted the tuning-era Arabic plan (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §12) and was resolved by the close-out that replaced the plan (§10.7.3; report §13, `eval/launch/free-stack-v2/decision.json`, run in CI by `tools.free_stack_decide`).

**Two disciplines that are easy to get wrong, stated so they are not.**

- **Judging Arabic answers with an English-tuned judge model is not obviously sound.** Before any Arabic Tier-2 number is treated as meaningful, the judge configuration is validated against a human-scored sample and its agreement rate reported. **Status, 2026-10-24:** the second rater on the current answers is a blind AI evaluator, not a person, and the founder waived the human-scored requirement on 2026-10-23. The measured rate (0.8438 on the 2026-10-22 answers, since answer relevancy became a graded judgment) meets the minimum, and every metric agrees at 0.70 or above, so Arabic Tier 2 is not refused (§32.45). An unvalidated Arabic judge produces numbers that look like evidence and are not.
- **Tier 2's own spend appears in the cost ledger under `activity = retrieval_eval_tier2`** (§25.2, §32.72, Group D of §18.9), so evaluation cost is visible rather than buried in a CI bill — and separable from every other development activity. **This holds only where the analytics sink is configured.** On a machine without `ANALYTICS_API_URL` and `ANALYTICS_TOKEN`, the ledger row is skipped, and the record's own `spend` block is the only account of the run. The local runs of 2026-10-23/24 (about $0.48) are recorded that way and not backfilled (founder decision, 2026-10-24).

**What the harness gates:** chunking parameters, silo boost weights, reranker inclusion, embedding-model changes, and any parser or OCR engine change from §10.3.4 — including the bake-off's own outcome, which is scored on this harness rather than on a vendor benchmark — and §11's memory parameters.

**The memory arm (B6, 2026-10-03).** §11.5 delegates the memory layer's cap, ranking, embedding model, ceiling and extraction prompt to this harness, which until B6 measured corpus retrieval only. Its memory arm is an authored, bilingual gold set (`eval/memory/v1/`: 16 students, 480 facts, 192 queries, 128 extraction cases — authored because no production memory store exists to sample, and said so in `eval/memory/README.md`), a pre-registration (`eval/memory/PREREGISTRATION.md`, with every later deviation dated in its §9), and two halves on this section's two cadences. **Tier 1 scores the product's memory layer on every merge** — `service.retrieve` and `service.comparison_set` over facts written through `service.add` — per language, with and without a query vector, at 30 and at 200 stored facts, against floors in `manifest.json`; it stays deterministic and inference-free by reading the embedding vectors the live half recorded rather than calling the provider, and it fails when the product stops scoring what the decision record says the decided configuration scores. **The live half** (`tools/memory_eval.py`, dispatched in CI as `memory_eval`) embeds, lexes, times and puts cases to the judge, filing its spend under `activity = retrieval_eval_tier2`; `report` derives every decision from that evidence into `eval/launch/memory_parameters.json`, which CI re-derives byte for byte on every merge.

---

## 11. Contextual Memory Layer

### 11.1 What is already decided

The persistence mechanism is `[DECIDED]`: a **structured-fact-primary, vector-secondary hybrid**, built directly on the committed Postgres instance (§4.1) — not a new database, not a third-party memory framework. `EULEN_MEMORY_ARCHITECTURE.md` is authoritative for this layer; this section restates it in backend terms and adds only what an implementation needs beyond it. **[DECIDED — §4.5.3; `EULEN_MEMORY_ARCHITECTURE.md`]**

**TencentDB-Agent-Memory, LangChain/LangGraph/LangMem and LlamaIndex are explicitly not adopted as dependencies**, each for a recorded reason. That decision stands until the Founder revisits it on proven benefit. **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2]**

**Revisitable on proven benefit, by Founder decision (clarification of 2026-10-20).** Neither the exclusion of these dependencies nor the choice of a bespoke, Postgres-resident memory layer is a bar. A framework, or a memory server such as Hindsight, may be evaluated self-hosted, or its ideas reimplemented natively on Postgres; adoption in either form is settled by the Founder on the evidence. **[DECIDED — revisitable]**

### 11.2 Storage

```
user_memories
  id              uuid, primary key
  user_id         uuid, references the student's account
  content         text            -- one plain-language fact
  category        enum            -- 'preference' | 'profile_fact' | 'safety_sensitive'
  source_turn_id  uuid, nullable  -- provenance
  status          enum            -- 'active' | 'superseded'
  university_id   uuid, nullable  -- the university this fact depends on; null = none (§11.7)
  major_id        uuid, nullable  -- the major this fact depends on; null = none (§11.7)
  edited_by_student_at timestamptz, nullable
                                  -- when the student last corrected or re-tied it; with
                                  -- `source_turn_id`, what makes a fact theirs (§11.5)
  standing        boolean         -- says how every answer should be shaped; always
                                  -- included, up to a limit, rather than ranked (§11.5)
  reviewed_at     timestamptz, nullable
                                  -- when the store's review last read this fact in its
                                  -- present words; null = not yet (§11.3)
  embedding_model text, nullable  -- the model that made `embedding`; a vector from any
                                  -- other model is never ranked with (§32.14)
  embedding       vector(N)       -- pgvector, from `content`; secondary ranking only,
                                  -- never the primary record of truth
  created_at      timestamptz
  updated_at      timestamptz
```

**[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.1; the two anchor columns ARCHITECTURE — §32.46, migration 0020; `standing` and `embedding_model` ARCHITECTURE — §32.79, migration 0022; `reviewed_at` §32.122, migration 0082]**

The embedding lives on the row here (unlike corpus chunks, §4.2, which separate it) because memory rows are few per user and are read as whole rows by the panel; splitting would add a join to the panel's simplest query for no benefit.

### 11.3 Lifecycle

After a turn completes — **never blocking the response** — an LLM call (`purpose = memory_lifecycle`, on the internal reasoning rung — §9.5) compares any candidate new fact against existing similar memories and chooses **ADD / UPDATE / DELETE / NOOP**. **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.3]**

- **The facts it compares against** are the `COMPARISON_LIMIT` (10) applicable facts the §11.5 ranking puts closest to the student's message — the message is embedded for it, charged to the turn's retention. **It is never asked to retire a fact the profile has moved past**: it decides what the student's message changes, and a stale fact retires by context instead (§11.7). **[ARCHITECTURE — §32.79]**
- **Its answer is refused unless production can carry it out**: an `add` or `update` carries the fact's text, an `update` or `delete` names the fact. A refused answer takes §9.6's one retry rather than being dropped without a trace. It also says whether a preference applies to every answer, which sets `standing`. **[ARCHITECTURE — §32.79]**
- **One message may change several facts**: the answer is a list of at most four operations (`MAX_OPERATIONS`), never two about the same fact, empty when nothing is new, each carried out as a single answer always was. What it treats as durable includes the student's decisions, the approaches that did not work for them and why, and work they are partway through. **[DECIDED — founder, 2026-12-12; §32.122]**
- **The store is reviewed as a whole now and then** (`eulen/memory/consolidation.py`): after the judge, in the same job and on the same retention, when eight facts are unread by a review or thirty days have passed (`reviewed_at`), one more call reads every fact that applies and may retire a duplicate, a fact a newer one contradicts, or a dated fact that has passed. It only supersedes, never writes, and never retires a fact the student wrote or corrected; a duplicate goes only where the fact kept for it still reads as the review read it and reaches every answer the duplicate reached. **[DECIDED — founder, 2026-12-12; §32.122]**

- A **user-initiated** delete from the panel is always a real, immediate `DELETE`.
- A **system-initiated** staleness resolution sets `status = 'superseded'`, preserving an audit trail for exactly the question a student might later raise ("why does it think I'm still in my old major"). It means the fact **stopped being true**. A fact that is true but belongs to a university or major the student has left is not superseded — it is set aside by its anchors (§11.7).
- The lifecycle job is idempotent per `source_turn_id`, so a retried job cannot duplicate a fact.
- The judge says what each fact it adds or revises **depends on** — nothing, the university, the major, or both — and compares a new statement only against the facts that apply in the student's present context (§11.7).
- At `PER_USER_CEILING` the judge may supersede one fact to make room — only one the system wrote and the student never touched, preferring one set aside by a change of context, then the least recently updated — and learns nothing when there is none. A student's own entry is never given up for it (§11.5, §32.77).

### 11.4 The panel

`EULEN_UX_BLUEPRINT.md` §6.6's visible, editable, first-person panel is direct relational CRUD against this table: read is `SELECT ... WHERE user_id = ? AND status = 'active'`, edit is `UPDATE ... SET content = ?`, delete is `DELETE`. No framework mediates it. **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.2]**

An edit re-embeds asynchronously; the row remains readable and rankable throughout, on its keyword and recency arms until the new vector lands. Changing the text clears the vector rather than keeping it, because a vector belongs to the words that produced it: §11.5's gate ranks a fact by its vector whenever `embedding_model` matches the query's, so a vector kept beside replaced text would be ranked on while being invisible to `memory.reembed`, which selects what to re-embed by `embedding_model` alone and so could never repair it.

The panel lists **every active fact Eulen holds, applied or not**, each marked `applies_now` and naming what it depends on (`depends_on`, `university`, `major`). A fact set aside because the student moved (§11.7) is still stored, so it is still theirs to see, correct, re-tie or hard-delete. A superseded fact is not in the panel, and an edit that names one is answered `not_found`, as one that names a deleted fact is. A student writing a fact says what it depends on (`depends_on`); left unstated, it depends on the present university or major its words name, and on nothing otherwise (§11.7); naming a university or major the profile does not hold is refused with the request-shape `invalid_scope` (§26.3) rather than filed under nothing. Changing only what a fact depends on leaves its text and embedding alone. A student marks a fact `applies_to_every_answer` to have it included on every turn rather than ranked (§11.5). **A full panel refuses a new entry** (`409 memory_full`, §11.5) rather than making room by giving up another fact: the student can delete any fact, applied or set aside, and ask again.

### 11.5 Retrieval

Per turn, memory retrieval is a **capped top-k selection** using hybrid keyword+vector ranking weighted by recency and relevance — **never "inject everything stored about this student."** This is what lets memory compete correctly inside the one shared, dynamically budgeted context window. **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.5]**

**The parameters §3 of the memory architecture left open were settled by B6 on §10.13's memory arm** (2026-10-03; the record is `eval/launch/memory_parameters.json`, the method `eval/memory/PREREGISTRATION.md`, the decision §32.79):

| Parameter | Value |
|---|---|
| Embedding model and dimensionality | `Qwen/Qwen3-Embedding-0.6B`, plain text on both sides, 1024 dimensions — for memory **and** the corpus, which share one query vector per turn (founder decision on B6's escalation) |
| Keyword arm | The share of a fact's lexemes the message carries, lexed by Postgres under the corpus's own text-search configuration for each text's script |
| Ranking weights | keyword 0.45, vector 0.45, recency 0.10, recency half-life 120 days; keyword never below vector (founder decision) |
| Per-turn cap | Up to `STANDING_LIMIT` (6) standing facts, newest first, then the `MEMORY_TOP_K` (20) best-ranked of the rest |
| Per-user ceiling | 200 stored active facts (retained: every memory function within 50 ms p95 at 200) |
| Extraction prompt | The revised instruction and validating answer schema in `memory/lifecycle.py`, which never retires by inference; comparison set as §11.3 states |

**A standing fact is always included** (founder decision, B6): a fact that says how the student wants every answer shaped matches no question in particular, so relevance ranking almost never surfaced one in a grown store. Up to `STANDING_LIMIT` are included ahead of the ranked selection on every turn, and priority-5 trimming (§8.4) drops ranked facts before standing ones. The judge marks standing preferences it learns; the student marks their own in the panel (`applies_to_every_answer`).

**An answer names the facts it drew on** (`EULEN_UX_BLUEPRINT.md` §6.6: memory "referenced inline where relevant"). When an answer is finished, the ids of the selected facts that were **in its context** (not trimmed off region B's end, §8.4) **and that its question touched** — the keyword arm matched at least one lexeme (`RankedMemory.matched`) — are recorded on the message (`messages.memory_ids`, migration 0074). `GET /v1/threads/{id}` returns them on the answer as `MessageResponse.memories` (`id`, `content`), resolved against the panel on each read (`memory.service.referenced`): to the turn's author only, only facts they still hold and that are active, in their present words — a corrected fact reads as corrected, a deleted or superseded one is no longer named. Every selected fact is in context, so "selected" alone would put most of a grown store under every answer; a shared word is the relevance signal a student can check against their own question, and the vector's similarity has no threshold that means "about this", so it never names a fact alone. Conservative by design: a fact never appears that the question did not touch. A shared thread's answers draw on no memory (§16.5.1) and name none. **[DERIVED — Chat workstream, founder-authorized in advance (2026-12-09 delivery assignment)]**

**Scored in the database.** Retrieval asks Postgres for each fact's lexeme overlap and pgvector for its cosine, so no vector leaves the database on a turn, and a fact's vector is ranked with only when the query's was made by the same model (`embedding_model`); otherwise it ranks on its keyword and recency arms (§11.6). An embedding-model change is followed by `python -m eulen.memory.reembed`, which gives every fact and corpus chunk the configured model's vector as Eulen's cost.

**The ceiling is a bound on what a student holds, enforced at the write.** `PER_USER_CEILING` (200) counts every stored active fact — applied or set aside (§11.7) — and is checked in `memory.service.add`, the one function that writes a fact, under the student's lock (`accounts.ledger.lock_account`), so no route, job or interleaving of them can exceed it. What happens at the ceiling depends on who is writing, and the difference is the design: **a student's own entry is refused** (`409 memory_full`, with `limit` and `stored` in `details`, copy in both languages, never an upgrade prompt), because superseding a fact removes it from the panel and would destroy something the student may have wanted to satisfy a request they did not know had a price; **Eulen's own inference makes room** by superseding one fact — but only a fact the system wrote and the student never corrected or re-tied (`source_turn_id` set, `edited_by_student_at` null), one set aside by a change of context before one that applies, then the least recently updated — and **learns nothing when there is none**. Deleting a fact frees exactly one place; editing never meets the ceiling. A fact's text is bounded at 500 characters, whoever wrote it, so the ceiling bounds size as well as number. **[ARCHITECTURE — §32.77]**

### 11.6 Reliability

Writes happen after the turn, off the critical path. On the read side, **a memory-store timeout degrades the turn to "answer without injected memory," never fails the turn** — the same "queue, never hard-fail" instinct §20 applies to inference saturation. **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.6]**

Memory events (created/edited/superseded/deleted) stream to Tinybird as an append-only log; Tinybird is **never** the live store the panel reads and writes. **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.8]**

### 11.7 University/major change — memory follows the profile

`EULEN_UX_BLUEPRINT.md` §5.10 fixed the *tone* of this moment and left the memory mechanics a `[BEST-JUDGMENT]` detail (§14). **Resolved 2026-09-29, at the instruction to close the item; the design below is the architecture's answer, marked so and overturnable, and it supersedes the interim this section used to describe.** **[ARCHITECTURE — §32.46]**

**The rule: a fact applies only in the academic context it was learned under, and whether it does is computed from the profile at the moment it is read.** Each `user_memories` row carries the `university_id` and `major_id` it depends on — either, both, or neither (null on an axis means "does not depend on it"). A turn is shown a fact only if every axis the fact names equals the student's *current* id on that axis (`memory.service.holds`); a student with no university on file is not "at" any university, so a fact that depends on one waits until they name it. **A change of university or major writes nothing to memory.** Facts from the context the student left are not shown to the model, are still listed in the panel (§11.4), and apply again if the student returns — changing back is the whole of the undo, and a mistaken edit costs nothing. Nothing is deleted, superseded or blended: blending would invent a fact the student never stated, and `superseded` means a fact *stopped being true*, which a fact about last year's coursework did not.

**Why not the interim this replaces.** It marked `profile_fact` rows superseded when their text contained the previous value, and it was never wired to the profile edit at all. Even wired it would have been unsound: a substring cannot see a fact that never names the old value ("my Statics instructor is Dr Ahmad"); it cannot match "JUST" to a fact written in Arabic, or in another spelling; a supersession is irreversible, so switching back restored nothing; and it left memory holding a second, divergent copy of what the profile already says.

| Question | Answer |
|---|---|
| Where is the dependency recorded? | At write time, from the student's profile as it stands. The judge (§11.3) says what each fact depends on — `general`, `university`, `major`, or `university_and_major` — and the application, not the model, turns that into ids. The answer is a classification, not a memory decision: it is applied deterministically afterwards, like §8.5's precedence. Whoever writes the fact, an axis left free is tied to the student's present university or major when the fact's words name it (`memory.service.bound`): the judge's classification is a floor, never a ceiling. In Arabic a name counts behind the letters joined to the front of a word too ("بجامعة اليرموك"), except a one-word name without the article, which such a letter turns into another word ("بتاريخ"). |
| Historical versus current | A fact about the past ("studied engineering for two years before transferring") is written in the past tense and depends on nothing, so it survives every change — exactly what a student would want remembered. |
| Who owns university and major? | The profile. The judge never remembers either as a fact — measured, it stored none of the enrollment statements on §10.13's memory arm. **A fact that states where or what the student studies, or anything about that place or programme, retires by context, never by inference** (B6 D11): its words name the university or major the profile holds when it is written, so it is tied there, and a move sets it aside while a return restores it, with no model call and nothing written. The judge is not asked to retire such a fact: it decides what the student's message changes, and asked to do it anyway it declined in 70 calls of 72 under every form it was shown (`eval/memory/PREREGISTRATION.md` D10, D11). A fact that names a university the profile does not hold when it is written is history, or the student's own record of it, and stays. Tier 1 checks both through the write path on every merge. |
| Which axis does a change touch? | Only its own. A transfer keeps `major` facts; a change of major keeps `university` facts; a fact about the programme itself (`university_and_major`) needs both unchanged. |
| The judge, after a move | It is shown only the facts that apply now, so a new statement can never revise a record that belongs to a context the student has left. |
| A turn written before a move | The job reads the profile as it stands when it runs, so a message sent before `users.context_changed_at` would have its facts filed under the wrong context. It is declined before anything is spent; an answer the judge gave while the profile moved is dropped (and charged — the call happened). |
| The same institution, spelled differently | Not a move. Curation aliases an uncurated row into a canonical one and a student keeps their id (§4.2); an edit that resolves to an alias of the entity already held changes nothing, emits no acknowledgement, and leaves the id — and every anchor — alone. |
| The profile names no university when a fact is learned | The fact is not tied to one; it depends on nothing rather than on a guess. |
| The student's own facts | Theirs to say: `depends_on` on write and on edit. Stated, it is final; left out, the fact is tied to the present university or major its words name, and to nothing otherwise — on a new text, in addition to what it already depended on. Naming a dependency the profile cannot supply is refused (`invalid_scope`), never filed under nothing. The panel re-ties or frees any set-aside fact (§11.4). |
| The ceiling | `PER_USER_CEILING` counts every stored fact, applied or set aside; a student's own entry is refused at it, and the judge may give up only an untouched inference, preferring one that is set aside (§11.5, §32.77). |
| Privacy | A set-aside fact is stored, so the student can see and hard-delete it (§4.6) and the platform export includes it (§25.4). |
| Cache | Region B changes when the selection changes; a change of profile changes its profile line in the same turn, so no extra invalidation exists. |

Shared threads inject no memory (§16.5.1), so they are unaffected. **[ARCHITECTURE — §32.46]**

### 11.8 The write path is a security boundary

Persistent memory is a distinct attack surface: **memory poisoning produces slow behavioural drift rather than the immediate anomalies single-turn prompt injection causes, and existing prompt-injection defences do not fully cover it.** The write/consolidation step is therefore explicit MVP security scope (§21.5), not assumed safe because it is "just memory." **[DECIDED — `EULEN_MEMORY_ARCHITECTURE.md` §2.7; `AIMWARE_CONCEPT.md` §4.15]**

Concretely: content arriving from an externally fetched document or a tool result is **never** a memory-extraction candidate; only the student's own authored turns are. The extraction call runs with the same injection defences as any other model call, and `safety_sensitive` is the only category that can carry a precedence implication — and it can never override a guardrail (§8.5).

---

## 12. Deep Research

### 12.1 What it is

A heavier, multi-step, more exhaustive research mode — broader academic querying (originally scoped as broader Elicit querying; the concept survives Elicit's removal unchanged, §10.8), longer synthesis — layered **on top of** the always-on baseline retrieval. **The escalation is what is tier-gated; baseline grounded retrieval is not.** **[DECIDED — §4.4.2, §4.9.2]**

### 12.2 Two entry points, one capability

- **Auto-suggested** — the router's second threshold (§10.2) crosses, and Eulen surfaces the choice rather than silently spending a tier-gated quota.
- **Manually triggered** — a persistent composer action, reachable on any query without waiting for Eulen to notice the need.

Both **draw from the same quota and the same tier gate**; there is no more generous allowance for choosing it yourself, and both name the cost before committing. Exactly **one named deep-research mode** exists, reached by two doors — deliberately, to avoid the mode proliferation the competitive research documented. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §6.3]**

Backend shape: both paths hit the same `POST /v1/threads/{id}/deep-research`, which requires an explicit `confirmed: true` — the confirmation is a server-enforced precondition, not a client-side courtesy, so a client bug cannot spend a student's quota silently.

**As built (founder decisions 2026-10-13).**

- **The auto-suggested door is an event, not a run.** A chat turn whose router score reaches `deep_research_suggest_threshold` (0.7, an unvalidated default kept in configuration) emits `deep_research_suggested` on its stream — with an empty payload, and only for a tier that can act on it — so the client offers the choice; nothing is started or spent until the student confirms.
- **A resend is the same request.** `POST /v1/threads/{id}/deep-research` and `POST /v1/threads/{id}/council` accept an `Idempotency-Key`, unique per student: a retried request returns the run or session the first one created instead of holding credits for a second.
- **The conversation travels with the request.** A run started in a thread carries that thread's recent active path — region C only (§8), never profile or memory, and in a shared thread labelled by author — read once at admission and kept on the run (`agent/context.py`), so the hold is sized against exactly what the calls send. Council does the same for the thread it is asked from.

### 12.3 The run

A Deep Research run is a **durable, resumable job**, not a long HTTP request:

```
deep_research_runs
  id, user_id, thread_id, status, query, plan jsonb,
  batches_completed, confidence numeric, stop_reason,
  credits_reserved, credits_settled, started_at, finished_at
```

**How a run researches** (§32.121; `eulen/agent/deep_research.py`, `eulen/agent/findings.py`):

1. **Plan.** One call splits the question into sub-questions and sets the first **tasks**: at most three, one for a narrow question. A task states what to find out, what to look for and in which kind of source, what it leaves to the others, what it must bring back, and whether the general web is unacceptable as evidence (`scholarly_only`, which removes web search from that task's sources).
2. **Investigate.** A round runs its tasks at once, each in a context of its own with its share of the round's allowance, the search tool and the skill tool. Each ends in a note. **A line of a note is kept only if what it quotes is literally in a passage that task was shown**, checked in code; the rest is dropped and counted. A figure the line states in its own words that those sources do not contain is marked in the record, so the report checks it against the passage.
3. **Re-plan.** Between rounds one call reads the record — each sub-question, its findings, how many distinct sources support it, what is still missing, and every search made, with the ones that found nothing — and sets the next tasks, raising a new sub-question where the evidence calls for one (eight at most). It decides *where* to look, never *whether to stop*: if it sets nothing usable or fails, the sub-questions still open are the next tasks, weakest first.
4. **Report.** Written from the run's passages, with the record as its map: each finding carries its passage's number, and every sub-question that could not be supported is named, so the report says so. The record adds about 2,000 tokens at most (`RECORD_TOKENS`, held for in `synthesis_reserve`) and is a guide, not a source: only passages may be cited.

No search is made twice in a run, by whichever task; a repeated one is answered from what it found. One task's provider failure costs that task and leaves its sub-question open; only a round in which every task failed is retried. A task that cannot be held for ends the research after its round, and the report is written from what the others found.

The run executes on the worker (§24) and survives a client disconnect and a worker restart. The rules that make that true, all in `eulen/agent/runs.py` and `eulen/agent/deep_research.py`:

- **One executor at a time, fenced.** An executor claims the run under its row lock with a `lease_token` and `lease_expires_at`, renews the lease in the background (`agent_run_lease_seconds` 60, `agent_run_heartbeat_seconds` 15), and every write it makes about the run is conditional on holding that token. An executor that stalled and was replaced finds it is no longer the holder before it writes anything.
- **Durable checkpoints.** `deep_research_runs.checkpoint` (jsonb) holds the dial and language the hold was sized for, the plan, the tasks planned and finished with their findings, every search made, the evidence gathered, the remaining search allowance, the stop reading, the last activity-trail position all of that covers, when it was stored and, once written, the report draft. A round is committed together with its checkpoint, so a retried or redelivered job continues from the last finished round: it does not plan again, repeat a search or write the report twice. A non-final failure hands the lease back and retries; only the final attempt fails the run.
- **Every call is on the ledger when it completes.** The write-ahead lines (`Turn.enable_write_ahead`) are persisted per call, so a crash loses progress and never cost, and a line, being `step_key`-idempotent, is never written twice. **Work a resumed run does again is paid for once**: the claim that resumes it makes every call since the checkpoint was stored Eulen's cost (`ledger.absorb_lines`, §18.9), then reads what the run has already spent (`student_spend`) and sizes its next step holds against it.
- **Exactly-once settlement.** Delivering the report, settling the hold and ending the run are one transaction under the row lock; `settle` and `release` are idempotent by status. A redelivered job finds a terminal run and does nothing.
- **Recovery.** `sweep_agent_runs` (every 60 s, §24.4) re-dispatches a run that has no live lease, is older than `agent_run_redispatch_seconds` (120) and has no job of its latest dispatch still in the queue, under a fresh deterministic job name `run_deep_research:{id}:{dispatch#}`. It covers a run no one ever dispatched (a scheduled task's run, a broker that was down at that moment) as well as one the queue gave up on. A scheduled task's own occurrence whose job is gone goes back to the dispatcher by the same sweep (§14.2).
- **Searches rank with the query vector.** Each search embeds its query with the same embedder a chat turn's retrieval uses (`ChatRuntime.embed`, held by the worker as `AgentRuntime.embed`) and ranks with the vector arm; the embedding call is a ledger line of the run's own, written with its round, and where no embedding model is configured or the provider cannot answer the search ranks lexically, as a turn does (§11.6). A deadline-prep task's search is embedded and charged the same way, to the task's own action.
- **A skill shapes the report, never the search** (§15.3). The run's skills — the student's, the plan's and any loaded mid-run (§15.5) — are kept on the run's checkpoint and preface only the report-writing call (ordinary user-role content, as a turn folds a skill, §15.2); the question the run plans and searches from is the question alone. The same holds for a deadline-prep task's retrieval query.
- **Progress and Cancel.** Each finished round publishes `research_progress` (with `run_id`) to the run's own stream, `GET /v1/deep-research/{id}/stream` (resumable with `Last-Event-ID`), and to the thread's activity stream, so every participant of a shared thread sees it. The start route announces a dispatched run's state (`queued`, `batches_completed` 0) on the thread's activity stream at once, and `GET /v1/threads/{id}` lists the thread's runs still `queued` or `running` (`ThreadDetail.research_runs`, oldest first, whoever started them, each exactly as `GET /v1/deep-research/{id}` reads); a run's read carries `created_at`, when it was asked for, which a queued run has before its `started_at`, so a client orders a thread's runs and Council sessions (`ThreadDetail.council_sessions`, also by `created_at`) together, so a reload, a second tab or another participant finds a working run without waiting for its next round. A run's `user_id` names the student who started it: reading, following and cancelling it by id stay theirs alone. `POST /v1/deep-research/{id}/cancel` records `cancel_requested_at` under the row lock: a run no executor holds is closed there and its hold released; a held run's executor sees the request before its next provider call, stops, and settles what it performed. Cancellation and the delivery of a report are decided under the same lock, so a cancelled run is never delivered; a report already written is still charged, because it was written. A report delivered into another thread than the one it was asked for in (§16.5.1) ends the run for both, and only the thread that holds it is given the `message_id`.
- **The activity trail.** On the run's own stream only, every step of the work is published as `research_trail` as it happens and kept in `deep_research_trail_items` (`eulen/agent/trail.py`): the sub-questions the plan set (`plan`, and again for those a later plan adds), each search made (`searching`, its query), each document read into the evidence (`source`, its title as its citations name it, once a run), a note per task as its round ends (`note`: the one sentence the task's note wrote for the student — shown only where the quotation check took nothing from that note: a finding kept, no line dropped, no figure its source lacks, no citation marker or word about how the work was done — its sub-question's `state`, `supported`, `open` or `unresolved`, computed from the kept findings, and `states`, where every listed sub-question stands, since a task on the question as a whole can move any of them), and the start of writing (`writing`). Each step carries `seq`, `round` and `sub_question_id` (null for a plan, the writing step and a task on the question as a whole), so a client groups parallel tasks by sub-question rather than interleaving them; nothing internal rides on any step (§26.3), and clients ignore a kind they do not know. `GET /v1/deep-research/{id}/trail` returns the whole trail in order with `last_seq` — bounded by the run's own allowances, 63 steps at the defaults, so never paged — under the same rule as reading the run: its student alone. A finished run has left the thread's `research_runs`, so its report leads back to it: a thread's read names the run and its question on the report message (`research_run_id` and `research_query`, the run's `query` as stored, on a departure snapshot's copy too) to that student alone, and null to every other reader, so the run's question is there from the first read. An export of the report follows the same rule: its student's is titled with the question, any other reader's with the thread's title or a neutral title in the exporter's language (`accounts.copy.EXPORT_NEUTRAL_TITLE`, "Eulen export" / «تصدير من Eulen») (founder, 2026-12-15). Positions are contiguous across steps and resets: a client follows the stream from its start keeping `high` (from `last_seq`), ignores any trail event at or below it — including a late copy from an executor that has since been replaced — applies the one at `high + 1`, and re-reads the trail on a jump (holding what arrives meanwhile and applying it by the same rule against the new `last_seq`), and once more when the run ends. The note's sentence is one extra line of the task note's own output (65 input tokens on `NOTE_INSTRUCTION`, one sentence of output per task), never a separate call. **Resumption never doubles it:** the checkpoint records the last position it covers, and the claim that resumes a run deletes the steps after it — the unfinished round about to be redone — in its own transaction and publishes `research_trail_reset` (`after_seq`, with its own `seq`), which tells a live client to drop them; positions are never reused (`deep_research_runs.trail_seq`). **The report streams once delivered:** after the citation check and the transaction that delivers it, the report is published on the run's stream as `delta` fragments that join to the message's `content`, then `research_progress` and `done` with `message_id`. The stream is a courtesy: on `done` the message is the report, and the deltas before it may be missing or partial.

**Stop condition.** The hardest engineering question in the feature is *when to stop*, and the naive answer — asking the model after every batch "do we have enough yet?" — is exactly the token-burning pattern the economic discipline exists to prevent, scaling linearly with crawl depth. Eulen uses a **statistical stop signal computed over the evidence it has gathered and never asked of a model — no completion call decides when a run has read enough** (§32.47). Its coverage term is the question's meaning against that evidence, measured with the run's metered embeddings; its consistency and saturation terms are lexical statistics over the evidence text:

```
confidence = 0.4·coverage + 0.3·consistency + 0.3·saturation
saturation = 1 − (recent_new_term_rate / initial_new_term_rate)
```

Saturation measures diminishing new-term rates over searched source evidence. The hybrid policy uses semantic coverage with lexical consistency and saturation, thresholds 0.55 for English and 0.70 for Arabic, and explicit source/batch minimums. These remain development thresholds: the existing calibration is not independent held-out evidence and does not demonstrate the requested ≤0.25% premature-stop bound. Provider-matched calibration and independent multi-source validation are required (§32.47).

**The signal reads substance, not packaging.** Term statistics are taken over the evidence text of each *distinct source* only; the citation wrapper, source headers and disclosure boilerplate Eulen adds around a passage are not evidence and are excluded, so they cannot register as agreement or as "nothing new". A reading is only trusted once it rests on `deep_research_stop_min_sources` (3; `_ar` for Arabic) distinct sources and `deep_research_stop_min_batches` (2) searched rounds: a run that has seen one source repeated, or whose searches were refused, is not saturated, it is under-informed. A round that could not search (allowance spent, search failure) is not a "nothing new" batch and does not advance saturation. **Nor is a run saturated while a sub-question was passed over**: each must be supported by two distinct sources or have had two tasks (§32.121). The condition is additional, so it can only make a run read more, never less. Arabic terms are word tokens after light stemming — letters folded for the common orthographic variants, the definite article and the clitics that attach to it removed, common inflectional endings and attached possessives stripped, and a stop-word list applied — so the signal does not depend on a lemmatiser.

A **hard batch ceiling and a hard credit ceiling** bound every run regardless of what the confidence signal says, so a pathological query cannot consume an entire window. A run that ends because its search allowance was spent says so (`stop_reason = search_ceiling`) rather than claiming saturation.

### 12.4 Tier gate

| Tier | Deep Research |
|---|---|
| Idle | **Not included.** The auto-suggested prompt never fires; the manual button is **visible but locked** (a capability other tiers rely on must not make the composer's layout tier-dependent). |
| Plus | **Limited**: one run per rolling 5 days |
| Pro | **Limited**: two runs per rolling 5 days |
| Max | **Full** allowance |

**[DECIDED — §4.9.2; `EULEN_UX_BLUEPRINT.md` §6.3, §10.2]**

**The split between the limited plans and Max is economically necessary, not a tier convention.** Simulated under heavy usage, unrestricted Deep Research on Plus costs roughly **21 percentage points of gross margin** (75.3% with, 96.6% without), which would push Plus materially below its 75% target. **[EVIDENCE — `EULEN_UNIT_ECONOMICS.md` §10.2]**

**"Limited" is one run per rolling 5 days on Plus** (`deep_research_plus_run_cap_per_5d`) **and two on Pro** (`deep_research_pro_run_cap_per_5d`; founder, 2026-11-11, §32.110), counted before the general pool's own admission check, which a run must also pass. **[DECIDED — founder, 2026-09-27; closes §33.2 item 2]** **A run that failed does not count** — a report Eulen could not deliver must not burn one of the student's runs — and the count is read under the account lock `start` takes, so two concurrent starts cannot both find room for the one run. **[DECIDED — founder, 2026-10-13]**

### 12.5 Cost shape

**A run is charged exactly what it costs, step by step — it carries no weight.** Every call it makes — the plan, each research round, the report's synthesis — is priced at the catalogue's rate for the model that served it and written as a ledger line (§18.6). **The report is paid for first**: the opening hold covers the plan, the first research round, and the synthesis, each as predicted (§32.108), and the synthesis stays held for the whole run. Every later call is held just before it is made, as predicted, and calls in flight together are each held for. When the student's windows cannot hold another round, the research stops there and the run proceeds straight to its report — a run always delivers what it researched, and it is never left holding more than one round beyond its report. **[DECIDED — founder, 2026-09-27; predictions in place of hard bounds, founder, 2026-11-09; `eulen/agent/deep_research.py`]**

**The report is left room under the 31-day ceiling too** (§32.108), at the most it can cost (`deep_research.report_bound`): a run is refused at the start, `cost_ceiling_reached`, where one research call and its report would not both fit, and its research stops while the report still does. Where something else the student runs takes that room first, the run fails at once and is refunded rather than retried, because the ceiling lifts over days.

The pre-2026-09-27 figure of ≈663 credits was a weight derived from an external seat's price (`$49/month ÷ an assumed 100 calls`), and that basis ended with Elicit's removal (§33.2 item 1). Nothing replaces it: what a run costs is now a measurement of every run rather than an estimate of any.

Deep Research debits the **same general credit pool** as everything else, not a separate allowance. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.2]**

---

## 13. Council

### 13.1 What it is

A **mode of Chat**, as Deep Research is — turned on in a thread's composer, deliberated in the background of that thread and answered in it — and not a behaviour folded into the highest reasoning level. **Max-exclusive.** Where Chat is Eulen answering directly, Council is Eulen answering by first deliberating with itself. **[DECIDED — founder, 2026-12-15 (§32.125), superseding "an independent, top-level surface — not a mode inside Chat"; `EULEN_UX_BLUEPRINT.md` §4.7, §7.6]**

### 13.2 Mechanism

1. The student turns Council on in a thread's composer and asks there (`POST /v1/threads/{id}/council`).
2. **Several independent agents — the same committed base model given different roles/framings, never different models** — each produce an answer without seeing each other's work.
3. Each agent reviews the *others'* answers (not its own), identifying what is strong, what is missing, what it would push back on.
4. A final synthesis pass, **in Eulen's own first-person voice, not a committee transcript**, combines the reviewed takes.

**[DECIDED — `EULEN_UX_BLUEPRINT.md` §7.6]**

The independent takes and the cross-review are **visibly shown** — a deliberate exception to the usual invisible-routing posture, because *seeing the deliberation* is the feature. Nothing about how the underlying model works is ever named: no model identity, no architecture, only the outcome. **[DECIDED]**

Persistence: `council_sessions` (one per question) and `council_takes` (one row per agent take and per cross-review, with `stage`, `position`, `agent_role`, `content`, `provider_request_id`), so the whole deliberation is durable, reattachable and exportable (§16.4).

**`agent_role` is a posture's label, never its prompt** — `precision`, `lateral`, `practical` or `skeptic` (`council.PANELIST_LABELS`). Storing and returning the take prompt put Eulen's own instruction to the model in front of the student, which §26.3's no-internal-disclosure rule forbids; migration 0026 rewrote stored rows to their labels. A call's provider request id is kept on its ledger line (`ledger_lines.provider_request_id`) — the one place an operator correlating a disputed call with the provider's records needs it. A take carries the same id for its own call (`council_takes.provider_request_id`); the locally minted `generation_id` it superseded named no call and was dropped by contract migration 0039 (§30.4).

**In the thread** (founder, 2026-12-15, §32.125; `eulen/agent/council.py`, `eulen/agent/router.py`). A session is asked by Deep Research's thread rule — `chat.service.postable`, so only in a thread the student may post in; in a shared thread it is gated, reserved and authored as theirs (§16.5); a new chat is a thread first (`POST /v1/threads`) — and carries that thread's recent conversation as region C, read once at admission (`agent/context.py`). **No message is posted for the question**: the answer's message names the session and its question to its student alone (`MessageResponse.council_session_id`, `council_question`, read through `AgentReads.reports`, by `research_run_id`'s rule), and is a `council` report, exported from the thread like a Deep Research report (§16.4) — titled with its question in its student's export and with the thread's title (or a neutral title in the exporter's language (`accounts.copy.EXPORT_NEUTRAL_TITLE`, "Eulen export" / «تصدير من Eulen»)) in any other reader's, so the question the read withholds is never in their file. **The answer is delivered in the transaction that completes the session** — `chat.service.deliver`, so into the student's own copy where they can no longer read the thread (§16.5.1), with the session's skills on the message, `council_sessions.message_id` set — and only then streams on the session's stream as `delta` fragments that join to the message's `content`, then `done` with that message's id; a Cancel and a delivery are decided under the same row lock, so a cancelled session delivers nothing. The thread's activity stream carries `council_progress` (`session_id`, `status`, and `message_id` once completed) when a session starts and when it ends (where the answer went into another thread, both are told the ending and only that one is given the `message_id`), `GET /v1/threads/{id}` lists the thread's sessions still `queued` or `running` (`ThreadDetail.council_sessions`, whoever asked), and a departure counts a session in flight as its student's part in the thread (§16.5.1). `GET /v1/council/sessions/{id}` returns `thread_id` (where the answer is), `user_id` and `message_id` beside every take and review in full, which is what a trail step's "read this perspective" opens; its student alone, `not_found` to anyone else. "Your session is ready" (`council_ready`) carries the answer's `message_id`, so `GET /v1/notifications` resolves its `thread_id` as it does a task's result. The top-level `POST` and `GET /v1/council/sessions` are retired.

**The activity trail** (`eulen/agent/council_trail.py`, `council_trail_items`). On the session's own stream only, each step is published as `council_trail` and kept: `convened` (`perspectives`, each `{id, label}` — the panelist's position and its stable label, `precision`, `lateral`, `practical` or `skeptic`, which the client words), a `take` per perspective as its independent take is kept (`conclusion`), a `review` per perspective as its review of the others is kept (`note`), and `writing` as the synthesis begins. Each step carries `id`, `seq` and `perspective_id` (null for `convened` and `writing`); nothing internal rides on any step, and clients ignore a kind or a field they do not know. `conclusion` and `note` are the one closing line the take or review writes for the student (`Summary:`, `council.CONCLUSION_INSTRUCTION`, `council.REVIEW_NOTE_INSTRUCTION`), cut from what is stored so neither the reviews, the synthesis nor a reader of the take rereads it, and **withheld (null)** wherever it cannot be shown as written: empty; longer than one sentence; carrying a marker or a code span; speaking as or of a model, a provider, a prompt or a system message; speaking as a panelist or of the panel's own working (its takes, a posture named as the speaker's, "independent thinkers", "what the others will say", being instructed or told to), in either language; repeating four consecutive words of an instruction the take or review was given, at least three of them content words (`council.INSTRUCTION_ECHOES`), or one of the instructions' own phrasings too common in their words for that check; or not in the question's language. Precision on the subject wins (2026-12-15): a sentence that names answers, views, thinkers or reviews as its subject is shown, because the trail already shows the perspectives and reviews openly. It costs no call: 53 input tokens on each take and 57 on each review — 440 a session at the default panel, measured with `inference.tokens.count_text` — and one sentence of output each; the instructions trail the panelist's own message, so no shared prefix changes. `GET /v1/council/sessions/{id}/trail` returns `{session_id, status, items, last_seq}` to the session's student alone (`not_found` to anyone else), the whole trail in order — bounded by the panel, `2 * council_panelist_count + 2` steps, 10 at the default, so never paged. **The client rule is the research trail's:** follow the stream from its start keeping `high` (from `last_seq`), ignore a trail event at or below it, apply the one at `high + 1`, re-read the trail on a jump (holding what arrives meanwhile and applying it by the same rule against the new `last_seq`) and once more when the session ends; on `done` the stored message is the answer. **A resumed session never redoes a step:** each `take` and `review` is written in the transaction that keeps its call's row, fenced by the lease, and `convened` and `writing` once a session under the row lock, so a session resumed after a crash or a lost lease — among its takes or among its reviews — reads back the calls it has and the steps that show them, and positions are contiguous with nothing to reset (there is no `council_trail_reset`). The trail survives a closed page and a restart because it is rows.

**Past deliberations** (migration 0088; founder, 2026-12-15). Each **completed** session posed before Council was a mode of Chat was given a thread of its own, owned by its student and titled with its question; its synthesis became that thread's answer message, named on the session; it got the trail its stored calls describe, conclusions and notes null; and its `council_ready` gained its `message_id`. A failed or cancelled one got no thread — no blank conversation in the student's list — and its read returns `thread_id: null`, so a link to it falls back to Chat. Idempotent and expand-only: `thread_id` stays nullable. A session still waiting or running then, or opened by the previous release since, gets a thread of its own when it first starts (`council._own_thread`); one that release completes after the migration ran is delivered into its thread, once, under its row lock, by the recovery sweep (`council.deliver_undelivered`), with its notice given the message.

### 13.3 The prefix-cache rule — the single largest cost lever on this surface

**Council panelists must not differ by system prompt.** The obvious implementation — a different system prompt per panelist — makes every panelist pay full uncached input price on the shared question, because the divergence sits *before* the shared content. **Each panelist's role is given as a trailing message instead**, letting N−1 panelists hit a warm prefix cache. Council is both Max-exclusive and the most token-hungry surface in the product, so this is potentially a large fraction of its input-token cost. **[EVIDENCE + ARCHITECTURE — synthesis §2.2; §32.32]**

This must be **measured on the actual served route** before being assumed; the measurement is listed in §33 as a pre-launch experiment, not as an unknown blocking design.

Cross-review calls follow the same append-never-prepend rule (§9.4) and are `purpose = council_review`.

### 13.4 Reasoning temperature

Council has **its own reasoning dial, independent of the Chat dial**, over the same levels the served model offers (§9.5) — a student might run everyday Chat at `high` and push Council to `max`. It is a separate stored preference (`users.council_reasoning_default`), and each level goes on the wire under its own name, as §9.5's table shows. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §7.6]**

It is set through `PATCH /v1/me/preferences` (`council_reasoning_default`) and returned by `GET /v1/me` on every plan, resolved as the Chat dial is, so a pause keeps it. A level the served model does not offer is invalid; a plan without Council, or a level above the plan's ceiling, is refused `not_entitled` and nothing is stored, because a plan without Council has no Council dial to set (founder, 2026-11-16). Until then nothing wrote the column, so every session ran at the configured default. **[ARCHITECTURE — `eulen/accounts/router.py`]**

### 13.5 Tier gate and quota

**Max-exclusive**, and Council draws against the **same general usage pool** as everything else, not a dedicated allowance. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §7.6, §10.2]**

Its Max-exclusivity is **confirmed to be a product/positioning choice, not an economic necessity** — simulated margin impact is negligible (within ±0.1 percentage points) on both Plus and Max. That is worth recording precisely so it is never later defended on cost grounds it does not have. **[EVIDENCE — `EULEN_UNIT_ECONOMICS.md` §10.2]**

**A deliberation is a durable, resumable, cancellable job, by the rules of §12.3.** It takes the same fenced lease, stores each take and review the moment it completes (`council_takes.position` gives a panelist's call its identity and the deliberation a stable order, and makes a resumed call idempotent), and a retried or recovered job makes only the calls it still owes; one that was paid for and not kept is made again at Eulen's cost (§18.9). The calls of a stage run in a task group, so one failing cancels its siblings instead of leaving them spending after the session was released. It runs at the reasoning setting its hold was sized for (stored on the session), not at whatever the student's dial reads when a worker gets to it. `POST /v1/council/sessions/{id}/cancel` and `GET /v1/council/sessions/{id}/stream` behave as their Deep Research counterparts; "your session is ready" is raised on completion only. **[ARCHITECTURE — 2026-10-13; `eulen/agent/council.py`]**

**A deliberation is watched unfolding, not polled.** Its activity trail (§13.2) shows each perspective's take and review as it is kept, on the session's own stream, and replaced the per-stage `council_stage` event the per-student channel carried before Council was a mode of Chat (founder, 2026-12-15). A past deliberation is found where its answer is: in its thread, which the thread list orders like any other, so the separate session list is retired with the surface. Reading a session the student asked is not gated on the Council entitlement, for §19.5's reason — the gate is on *asking*, and a downgraded student's access being dormant never hides their own record from them. **[ARCHITECTURE — 2026-10-16, revised 2026-12-15; `eulen/agent/council.py`, `eulen/agent/router.py`]**

**One hold for the whole session, as predicted; an exact charge at the end.** A Council session holds the 97th percentile of what whole sessions have measurably cost (`HOLD_QUANTILE` at its conformal rank, which is the costliest session measured until a level has 66; §32.109), plus what a longer question or conversation adds to every call, all of it before the first call. A level no session was measured at is built from its takes, reviews and synthesis instead. Half a deliberation has no answer to give, so a session is refused at the start, `cost_ceiling_reached`, where the 31-day ceiling has no room for its reviews, which are out together, each at the most it can cost once its takes are paid for (`council.reviews_bound`). Each call is cleared at its own worst case as it leaves (§32.108), and the session is charged the exact catalogued cost of the calls it made (§18.5, §18.6). The panelist count is `council_panelist_count` (4), and the same setting sizes both the hold and the economics simulator, so the two cannot diverge. **[DECIDED — founder, 2026-09-27; predictions in place of hard bounds, founder, 2026-11-09; `eulen/agent/council.py`]**

---

## 14. Agent Tasks & the Scheduler

### 14.1 Scope

All three shapes are in scope as genuinely distinct capabilities under one "agent tasks" umbrella, **Max-tier**. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §7.4; `AIMWARE_CONCEPT.md` §4.9.2]**

1. **Recurring monitoring** — a standing instruction that runs on a schedule and pushes a result *when there is something worth surfacing*. **Silence is the default; a result is the exception** — never a "nothing new" notification.
2. **Deadline/exam-driven prep** — the student sets a date; Eulen proactively assembles material, practice questions or a study plan building toward it, with visible progress, over several runs before the date (§14.2, §32.134).
3. **Parallel multi-part research** — several independent research or drafting jobs handed off at once within a session, surfaced as a visible, individually trackable task list.

**One shared UX contract binds all three:** the student always knows a task is running (never invisible background magic), always gets a real result or an honest "nothing worth surfacing yet" if they ask, and can cancel or edit a standing task at any time. **[DECIDED]**

### 14.2 The scheduler

**A durable, event-sourced schedule table in Postgres with a dispatcher process — never cron, never a distributed periodic-task scheduler.** Per-user schedules with timezone semantics are data, not deployment configuration; cron cannot express "this student's Tuesday 9pm in Amman" and cannot be edited by a student at runtime. **[ARCHITECTURE — §32.8]**

```
scheduled_tasks
  id, user_id, thread_id, kind, instruction, skills text[],
  schedule_kind enum('recurring','deadline'),
  rrule text null, timezone text not null, next_run_at timestamptz,
  deadline_at timestamptz null,
  status enum('active','paused','completed','cancelled'),
  last_run_at, consecutive_failures, created_at,
  idempotency_key text null, rescheduled_at timestamptz null

task_runs
  id, task_id, started_at, finished_at, status, result_ref null,
  surfaced bool, credits_settled, failure_reason null,
  failure_code text null, result_message_id uuid null,
  research_run_id uuid null, result_excerpt text null
```

Semantics, each closing a real bug class documented in `deepseek-harness`'s own scheduler and carried in deliberately:

| Rule | Why |
|---|---|
| **Occurrences are found without walking the task's whole history** | A minutely or hourly rule is generated from the last lattice point before the lookup rather than from `DTSTART` (`scheduling._walk_start`), so a five-minute task a year old costs the occurrences near now, not ~105,000 per advance; the series is the same one (checked against the full walk over seeded random cases and DST transitions), and `COUNT` and the daily-and-longer frequencies, whose series depends on where they start, still walk from the anchor. The zone database is a declared dependency (`tzdata`), not the host's |
| **Minimum recurring interval: 5 minutes** | Admission proves the entire UTC time grid against every future offset change in the locked `tzdata` package; a short prefix cannot establish this floor. `dateutil` parses RFC rules and Whenever's public TZif/POSIX transition API supplies timezone changes. Single-rule validation is bounded to 20,000 transitions; `COUNT` is at most 4,096. Rules whose safety cannot be proved are rejected, even if additional filters might make them safe. Existing rows are revalidated when advancing or resuming; an unproven schedule pauses with a recorded reason rather than queuing an unsafe next occurrence. **[DECIDED — founder, 2026-10-14: preserve the floor and reject rules unprovable within bounded validation; never silently skip close occurrences.]** |
| **All instants stored RFC-3339 UTC**, with an **explicit timezone required** on the task — never inferred from context | An inferred timezone silently misfires for a travelling student |
| **DST gaps rejected; DST overlaps resolve to the earlier instant; occurrences strictly increase in UTC** | Both are otherwise silent, once-a-year misfires; and a repeated wall-clock hour must never hand the scheduler an instant it has already booked (`next_occurrence` returns only instants strictly after the one asked after, so a job that runs late through a fall-back cannot violate `task_runs`' unique `(task_id, scheduled_instant)`) |
| **A fork does not inherit its parent's reminders** (§7.3) | Fork-on-edit would otherwise duplicate standing jobs |
| **Runs are idempotent per `(task_id, scheduled_instant)`** | A dispatcher retry must never double-charge or double-notify |

**[EVIDENCE + ARCHITECTURE — synthesis §2.19; §32.8, §32.26]**

The dispatcher polls for due rows with `SELECT ... FOR UPDATE SKIP LOCKED`, enqueues an ARQ job per due task, and advances `next_run_at`. Two dispatcher replicas are safe by construction.

**A one-shot deadline prepares ahead of the deadline, not at it** (founder decision 2026-10-16). The task carries a preset lead — `at_deadline`, `one_hour`, `one_day`, `three_days` or `one_week` — stored as `scheduled_tasks.prepare_before_minutes`, and its first occurrence is `deadline_at` minus that lead, an absolute offset from an aware instant that DST cannot move. A `parallel_research` task runs that once, a day before unless the request says otherwise; a deadline closer than its lead is **refused** with a `422` that names which of the two to move, rather than scheduled late or silently shortened.

**A `deadline_prep` task prepares several times before the date** (founder instruction, 2026-12-22; §32.134). Its lead says when preparation *starts* — a week before, unless the request says otherwise — and it runs again at each of 3 days and 1 day before the deadline that the lead has not already reached (`tasks.PREPARATION_RUNGS`): `one_week` runs three times, `three_days` twice, and `one_day`, `one_hour` and `at_deadline` once. A task made after its start should have passed is not refused: it starts now and goes on at the rungs still ahead, waiting instead for a rung less than twelve hours away. A pause, an edit or a downgrade never makes it repeat a run that began: it goes on from the next rung ahead, and an edit that moves the deadline past every rung prepares for the new date at once, or on resume where the task was paused. The rungs are computed from the deadline and the lead, never stored, so an existing one-day task still runs once; `TaskResponse.upcoming_runs` lists what is left, exactly as the scheduler will run it. Each run is held and charged on its own, and is told which preparation it is and what the earlier ones gave (at most the latest two, 4,000 characters each, never into a shared thread), and its flashcards are told what the task's earlier sets ask. An explicit recurrence rule keeps its own occurrences.

**What a run knows of the course.** A task about a catalogue course reads its name and what its university publishes of it — the lines a conversation about the course reads (`inference.audience.course_lines`, for the person's role and language) — and is asked to work across its topics and to give each part of its assessment the room its share of the mark calls for, each only where the course publishes it.

One account holds at most `agent_tasks_max_per_user` (50) standing tasks.

**Idempotent per run holds across a redelivery, not only across a dispatch.** The unique `(task_id, scheduled_instant)` stops the dispatcher opening an occurrence twice; it does not stop the *worker* running one twice, and it does: the worker retries a job whose closing bookkeeping failed (§24.3), with the run still `running`. An occurrence therefore writes what it did onto its own `task_runs` row — its `credits_settled`, `result_ref` and `failure_reason` — **in the transaction that settles or releases its charge** (a monitoring check's new fingerprint moves in the same transaction, a parallel-research run's launched Deep Research id in the one that holds its credits, and a preparation's message in the one that delivers it). A job that finds that record concludes the occurrence from it and never does, or charges for, the work again. Recording an occurrence as finished, booking the next and recording what its student is told are one transaction, so a failure between them cannot leave a task with no next occurrence or an ending nobody hears of. **An occurrence whose job is gone is found**: the recovery sweep (§12.3) gives one that has neither a due row nor a job in the queue a new due row (`recovery.recover_occurrences`). One that had not begun then runs. One that had is concluded as `internal_error` and not run again, because whatever ended every attempt at it could end every worker it is given; that waits until any worker still on it has run out of time, so a queue that lost the job of a working one never has its student told it failed and then given its result. `credits_settled` is the credits the student was charged, `0` for a run that charged nothing, and null only where no figure was recorded (a dormant skip, an internal error, a parallel-research run, which is charged as its Deep Research run). **[ARCHITECTURE — 2026-09-29; `eulen/agent/tasks.py`]**

**What the agent-tasks surface reads, and how a standing task is edited** (frontend-driven enhancements, 2026-12-09; migration 0076). Each is additive to the contract.

- **Refusals carry a code.** A create, edit or resume that fails a stated rule answers `422 invalid_scope` with `details.code` — `task_limit_reached`, `monitoring_url_required`, `monitoring_url_not_public`, `deadline_required`, `recurrence_required`, `recurrence_invalid`, `recurrence_too_dense` (the five-minute floor), `timezone_invalid`, `local_time_nonexistent`, `no_future_occurrence`, `lead_exceeds_deadline`, `run_now_not_allowed` or `task_not_editable` (`tasks.TaskRefusal`) — beside the English `details.reason`. A client words the code; nothing parses the prose.
- **Results are typed.** `result_ref` overloads a message id, a Deep Research run id and raw text, and stays as it was for the notifications that read it. Beside it each run records the message its result was delivered as (`result_message_id`: a deadline-prep increment, a monitoring digest posted to the thread, a parallel-research report once its run completes), the run a parallel-research occurrence launched (`research_run_id`, kept after the run completes), the text of a result delivered nowhere (`result_excerpt`) and the failure's stable code (`failure_code`, `TaskRunFailure`: `target_lost`, `target_removed`, `not_attempted`, `window_full`, `allowance_exhausted`, `internal_error`, `account_deleted`, `not_entitled`, `research_not_started`, `research_failed`, `writing_failed`, `no_thread`, `schedule_invalid`), each written in the same transaction as the column it types. The code says whether a failure was the page's, on a redelivery too, so a check that did not happen never moves the self-pause (§14.3). A launched run's report is kept when it lands before its occurrence concludes. An occurrence of any kind whose window cannot hold it is skipped with `window_full`. One whose account already runs as many actions as it may (§18.5) is neither skipped nor failed: it is looked at again every minute until there is room. **Where its owner keeps auto-resume on** (`users.auto_resume`, §7.9, §32.123), a `window_full` occurrence is booked again for the instant the window can hold it — ahead of the series' next occurrence and of the deadline, and not at all where it would fall after either. The migration backfills `result_message_id` and `research_run_id` where they are unambiguous, and `last_run_at` — now written for every occurrence that ran, whatever the task's status — from the newest run that was not a dormant skip.
- **Every task has a thread.** `thread_id` is optional on create; without one, a private thread is opened for the task in the same transaction, named after its instruction (`chat.service.create_named_thread`).
- **Run now.** `run_now` makes a `deadline_prep` or `parallel_research` task with `schedule_kind=deadline` and neither a deadline nor a rule due at the moment it is created; the dispatcher's next poll claims it, and the task completes after its one occurrence. Paused before that occurrence started, the task has none — the pause withdrew it, and with neither a rule nor a deadline there is no successor to compute — so a resume books it at the moment of the resume and the task is active again; once any occurrence of it has started, other than one the window could not hold, a resume completes it as it does every one-shot task (`tasks.resume`).
- **Editing.** `PUT /v1/tasks/{id}` replaces the instruction, schedule, target and skills of an active or paused task, validated by the create's own rules (`tasks._validated`) and the plan's gate; `kind` and the thread are fixed. An active task's unstarted occurrence is withdrawn and the next booked from now, in one transaction; a paused one is stored, must still have a future occurrence, and is scheduled by resume. A changed rule or timezone is re-anchored at the edit (`rescheduled_at`), so `COUNT` and whatever the rule leaves to `DTSTART` count from the edit, while an edit that keeps both keeps the task's anchor; a changed URL forgets the old page's fingerprint and failures, and a check of that page still under way moves neither. An occurrence already under way when the edit lands books no second successor: `_advance` locks the task row and keeps one already booked. An edit, a pause, a resume and a cancel (`PUT`, `PATCH`, `DELETE /v1/tasks/{id}`) all read the task under the same `FOR UPDATE` row lock, so they run one after the other: a resume racing an edit computes its occurrence from the edited schedule, and a pause racing a cancel finds the task cancelled. Only an active task pauses and only a paused one resumes; either asked of a task in any other status changes nothing.
- **`Idempotency-Key` on create**, unique per student, so a resend makes one task and one thread.
- **Reading.** `GET /v1/tasks` is cursor-paginated by `(created_at, id)` with a repeatable `status` filter; `GET /v1/tasks/{id}` reads one; `GET /v1/tasks/{id}/runs` is cursor-paginated by `(scheduled_instant, id)` and leaves out the one occurrence booked and not yet started, which the task's `next_run_at` already names. A task carries its `thread_id`, `monitoring_target_url`, `created_at` and `last_run_at`. `GET /v1/capabilities/tasks` answers every account with the limit (`max_standing`), what the caller holds of it (`standing`) and the most one monitoring check can cost (`monitoring_check_credits`).

### 14.3 Recurring monitoring, and its honest failure state

A standing task like "watch this course page weekly" pins a specific region of a specific page. **If that page is restyled between runs, a naive selector silently returns empty and the task reports "nothing new" forever — exactly the failure the §14.1 contract forbids.** This is not hypothetical; it is the normal lifecycle of a university course page.

Two mitigations, in order:

1. **The origin's own answer, then Firecrawl's.** A `404` or `410` is the page saying it is gone, and Firecrawl's `changeTracking` verdict `removed`, where the hosted rung supplied one, says the same; either is a lost target, never "nothing new." Both are structural rather than selector-based, so a restyle does not read as "unchanged." (Until 2026-10-10 Firecrawl's verdict was the primary signal; it exists only on rung 2, and a check that never reaches rung 2 has no verdict to read.)
2. **Adaptive element relocation** (a thresholded structural-similarity scan that either recovers the element or fails honestly and loudly) is scoped **narrowly to recurring monitoring only** — never wired into Deep Research, where it has no target. Eulen's version is the content fingerprint on the task row (`boundary.ExtractedDocument.content_hash`, the local confirmation of §10.10): if the page still extracts to something and that something differs, the change is real content; if it no longer extracts to anything usable, the task has lost its target and says so.

**A check is a fetch down the same ladder as everything else Eulen reads** — `resolve_and_pin` on every hop, the per-host throttle, the cheap rung first and the hosted rung only on a defined failure signal, then the choke point (§21.4). It deliberately does not read the shared page cache: a check exists to learn what the page says *now*. A monitoring target is validated when the task is created (`guard.admissible_url`: syntax only, because where a host points is asked again at every occurrence) and the changed excerpt reaches the digest model between the grounding delimiters, as data (§21.3). A check that did not happen — the host asked to be left alone, or the one rung that could read the page was refused — is `not_attempted`, not a lost target. **[ARCHITECTURE — revised 2026-10-10, §32.80]**

A task that cannot locate its target records `failure_reason` and surfaces an honest degraded state; it never reports "nothing new." After N consecutive failures the task pauses itself and notifies. Only the page's own failures count, and only a check that read it clears them: a check that did not happen says nothing of the page and leaves the count as it was. **[EVIDENCE + ARCHITECTURE — synthesis §2.17; §32.48]**

**The first successful check establishes a baseline; it is not a change** (`CheckOutcome.BASELINE`, founder decision 2026-10-13). Nothing can have changed on a check that never ran before, so the first reading records the page's fingerprint and nothing else: no digest, no notification, no charge — the hold is released and what a hosted read billed is Eulen's (§18.9). A page that cannot be read on the first check is still a lost target or `not_attempted`.

**What a check costs.** A check is one metered action, settled last — after any change has been put in front of the student — so it is charged if and only if it completed and delivered. A check that **completed** (read its page and could say whether it changed: `unchanged` or `changed`) is charged its exact cost: what its hosted reads billed and, where something changed, the digest that says so. **Since the check reads down the ladder, a page a plain request can read costs the vendor nothing, and so costs the student nothing** — the quoted figure is a ceiling (below). **That includes a check that found nothing new**: verified silence is the service the student set up, and it reaches them as a run with `surfaced` false, no `failure_reason` and a `credits_settled` figure — never as a notification (§14.1). A check that **could not read its target** (lost, removed, blocked or restyled to nothing) is released whole, and what the vendor billed for the attempt is Eulen's, recorded as `failed_action` (§18.9 Group B); it is reported as the degraded state above. A check that was never run — skipped for the window, the vendor's ceiling, the host's request to be left alone, or because the student's absorbed budget cannot cover one more — charges nothing. A monitoring task states, before it is created, **the most one check can cost** (`check_credits`, §18.8): the ceiling for a page that needs the hosted rung, and nothing where the deployment has none. The rule lives in `CheckOutcome.completed`. **[DECIDED — 2026-09-29, at the founders' direction to close §33.2 item 7; §32.78; revised 2026-10-10, §32.80]**

### 14.4 Tool-loop guards

Agent tasks, Deep Research and Council all issue tool calls in a loop, and a runaway loop spends a student's credits. Two guards, both from the same verified reference implementation:

- **Repeat-tool-reminder** — an advisory loop-breaker chained on canonicalized (tool name + arguments), where untracked bookkeeping calls correctly do *not* launder a detected loop.
- **Cooperative per-tool timeouts**, declared by the tool itself rather than imposed uniformly.

Plus **hidden, non-model-facing budgets** on web-search result count, query count and output characters, with **round-robin merging across multiple queries** rather than concatenate-and-truncate — which keeps the tool schema stable regardless of budget changes and gives better coverage per token.

**The semantics are per run unless stated.** The tool-call ceiling, the query budget and the result budget are per *run*, carried across rounds in the checkpoint; the result and query budgets are *paced* (each round may use its share of what remains of the rounds left, so the first round cannot spend the run's whole allowance); the output-character budget is per *round*. The calls of one model turn run together and are admitted call by call against the ceilings, merged round-robin across the turn's queries so no query's results are crowded out by an earlier one, and every result that is dropped, refused or already known is answered to the model in words (a notice), never silently truncated — evidence the model was not shown is never counted as seen. A repeated query is remembered across rounds with what it found (`research_tools.ResearchBudget.asked`), and answered from that; the reminder is one loop's. **[EVIDENCE + ARCHITECTURE — synthesis §2.19; §32.49]**

**A final answer cut off at the output bound is carried on, not thrown away.** **[DECIDED — founder, 2026-12-15]** When the loop's answer stops at the output bound, the same request is sent again with the answer so far as an assistant prefix (the provider's Prefix Completion, served under `/beta/`), up to two times (`toolloop.CONTINUATIONS`). Each continuation is one more held step, and it reads the whole cut-off request from cache because it replays that request unchanged with the same tools. An answer still cut off after both, or a continuation that asks for a tool instead of writing, fails the step exactly as before (`answer_of`, founder, 2026-10-17). The chat turn does not continue: its output bound is the student's reasoning dial (§18.5), and a truncated chat answer stays `truncated`.

### 14.5 Tier gate and downgrade

Max only. On downgrade or payment failure, scheduled tasks go **dormant, not deleted**, and resume exactly where they were on re-upgrade (§19.5). A dormant task's `next_run_at` is preserved; the dispatcher skips tasks whose owner lacks the entitlement, re-evaluated at dispatch time rather than cached. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.8]**

**A finite schedule is frozen while dormant; an unbounded one advances** (founder decision 2026-10-13). An unbounded recurrence loses nothing when a dormant tick is skipped, but a one-shot deadline or a rule bounded by `COUNT`, `UNTIL` or the task's own deadline (`scheduling.is_finite`) would lose an occurrence it can never get back. Such an occurrence is kept unstarted and re-checked every `scheduled_task_dormant_recheck_minutes` (30), so a re-upgrade runs it soon after the student returns (`tasks._freeze`). An account that has not accepted the texts in force is treated the same way (§5.7).

**Output that may derive from private material is delivered privately.** A deadline-prep increment written into a thread that has since been shared is delivered to the owner's own copy, not in front of the group (`chat.service.deliver(private=…)`, §16.5.1) — the same rule a Deep Research run follows when it began before its thread was shared (`RunCheckpoint.read_private`).

---

## 15. Skills

### 15.1 What a skill is

A named instruction bundle that shapes how Eulen writes a piece of work — its method, its style, its format, the shape of what comes back — without changing anything Eulen may do. **Skills are Eulen's own: written, owned and maintained by Eulen.** A student cannot create, edit, publish, adopt or delete one, and **every plan has every skill**, with no entitlement gate. **[DECIDED — founder, 2026-11-12, §32.112; supersedes the three provenance tiers, the community library and the per-plan ladder this section and `EULEN_UX_BLUEPRINT.md` §7.5 described]**

The library is code, `eulen/services/skills.py`, reviewed like every other model-visible text: each skill's identifier (which is also its slash command), its category, its English and Arabic name and one-line description, the phrases in either language that ask for it, and its instruction. Nothing about a skill is a database row. A row that records skills stores identifiers, read back leniently (`recall`), so a skill Eulen later retires is skipped rather than failing work a student already asked for. The module validates itself at import, so a release with a malformed library never starts.

**The launch library is six citation styles in one category**: APA 7, MLA 9, Chicago (Notes & Bibliography), Turabian, IEEE and Harvard. Every other category is deferred (founder, 2026-11-12).

### 15.2 Security: structurally limited privilege, not review

**A skill can never invoke anything, or reach any privilege, beyond what a normal student turn already could. Running a skill is architecturally identical to the student typing its instruction** — no tool, no reasoning level, no retrieval decision, no entitlement and no bypass of the prompt-injection defences. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §7.5, reaffirmed by the founder 2026-11-12]**

Enforcement is structural. A skill's instruction is folded ahead of the student's own words in the work's own request (`services.skills.fold`), as ordinary user-role content, and never enters region A; the tool-selection function receives no skill-derived input; and the one surface that offers tools at all — Deep Research's research rounds — offers the same set with every skill active or none, because its skill loader (`load_skill`) is always offered. `tests/eulen/agent/test_skill_privilege.py` holds all three. **[DERIVED + ARCHITECTURE — §32.50]**

**A citation style keeps §10.12's guarantee.** A grounded answer's `"quote" [n]` is what is verified, and a number anywhere else is removed (`citations.strip_bare`) — except a numbered reference list's label that starts its line, carries the number of a verified quotation and names that passage's title (founder, 2026-11-13; §10.12) — so a style governs how sources are named in prose and how reference lists are written, and never the passage marker. The shared rule every style begins with asks for exactly that label, so an IEEE list a student asks for keeps its numbers. Retrieved passages carry a title and a page and nothing else, so a style never invents an author, a date or a DOI: a missing element is the style's own missing-element rule (`n.d.`, a title in the author's place).

### 15.3 Where skills apply

Chat answers; Deep Research (the report — never what the run plans or searches for); Council (every take, review and the synthesis); Writer drafting; flashcard generation; and scheduled tasks (a monitoring digest, a deadline-prep increment and its flashcards, and the Deep Research runs research tasks launch). **Never** to titles, conversation summaries, memory, the weekly recap or the router itself, and no skill is picked automatically for a greeting or small talk. **[DECIDED — founder, 2026-11-12]**

### 15.4 Choosing skills: the student

Every request that can follow skills carries `skills`, a short list of identifiers: a chat message, Deep Research, Council, a task, a Writer draft and a flashcard set. A client builds its menus, chips and slash commands from `GET /v1/skills` — the library by category, names and descriptions in the student's language, never an instruction — and can offer a skill while the student is still typing from `POST /v1/skills/match`, which matches the draft against each skill's phrases in either language, deterministically and without a model call or a charge. A client may send the draft as it stands, up to the length a chat message may have; a draft past 24,000 characters is read at its first and its last 12,000, where a student says what they want done, so matching costs the same however much was pasted between them.

**Per message, never a stored preference.** A client may pre-fill the last choice; the backend applies what each request carries. **An edit or a regenerated answer carries the original message's skills**, as it carries its attachments, so an alternative answer is another answer to the same request.

### 15.5 Choosing skills: Eulen

The model picks skills on its own, on a call the work already makes wherever one exists:

- **Chat.** The router's classification (§10.2) also lists the skills the message calls for: the menu and a selection rule ride its trailing instruction, and it is told which skills the previous answer followed, so a student working in one style is not made to ask again. A classifier that cannot answer picks none. A turn whose student chose a skill in every category is not asked: their choice outranks any pick, so the menu is left off the call and the classification is cached apart from one that carried it. Deep Research's plan leaves it off the same way.
- **Deep Research.** The planning call lists the skills the report should follow, and every research round offers `load_skill`, so research that finds the report needs a style can add it while it runs. Loaded skills are kept on the run's checkpoint.
- **Council, Writer drafting, flashcards and task runs.** One `skill_selection` call at the internal reasoning level, made only where a category is still free and charged to the action it selects for (`services.skills.selection`, the one sequence all four follow). A selection the student's credit cannot clear refuses a draft, a set or a session, whose own call would be refused next; a task run keeps the task's own skills and goes on, because its own call has a gentler answer to the same refusal (§14.3). A flashcard set selects only from words the student gave it (its title); a request with none has nothing to select from.

The selection rule asks for a skill only where the student asks for what it does — for a citation style, when they name it or ask for references in a style they named — never on a guess. A selection the provider cannot answer, or answers with an identifier the library does not have, degrades to no automatic skill; only a credit refusal propagates.

### 15.6 One skill per category

**At most one skill of a category is active on any piece of work, from every source**, and one module decides it (`services.skills.resolve`, `combine`, `load`):

- Two skills of one category in a request are refused, `422 skill_conflict`; an identifier the library does not have is `422 unknown_skill`.
- **A student's choice always holds its category.** An automatic pick fills only a category left free.
- **A skill loaded mid-run into a taken category is refused, and the one already active stays**, because it has shaped everything written so far.
- A Council session settles its skills once, before the first take, and stores them (`council_sessions.applied_skills`), so a resumed session follows the skills its first takes followed and pays for the choice once.

**A category may be for chat alone** (`Category.chat_only`, §32.132). The study-method category holds Teach-back, which works over several messages; Deep Research, Council, tasks, card sets and Writer drafts write one thing and never offer it, and answer `unknown_skill` if asked for it. `GET /v1/skills` carries `chat_only`, so a client offers it only beside a message.

### 15.7 Records, cost and holds

A student's message records the skills attached to it and an answer the skills it followed (`messages.skills`), which a `skills` stream event announces before the answer arrives. Deep Research, Council, tasks, card sets and assistant edit requests record theirs too (§4.2). The instructions are never sent to a client.

Measured with the request path's tokenizer (2026-11-13): a citation-style instruction is 468 to 550 tokens, paid on each request it applies to; the router's skill choice adds 274 tokens to a turn's classification — 296 where it names the previous answer's skill — on every turn that leaves a category free, and Deep Research's plan 274 the same way; a selection call is region A, the request and 276 tokens. **A hold covers the most a request could carry before the choice is made** — the longest instruction of every free category (`WORST_CASE_TOKENS`) and, where a channel makes one, the selection call. A chat turn makes no selection call and its hold is a measured turn's (§18.5), so that hold adds the same longest instruction as a fixed figure the kernel states (`TURN_SKILL_TOKENS`, held equal to the library's by test), and beside it the most the skill choice adds to the router's call (`TURN_SKILL_CHOICE_TOKENS`, held equal to the router's own text by test) — and a chat turn's §8.4 floor is checked with that worst case before the router speaks, so a pick made later never refuses a turn that was accepted.

---

## 16. Workspace: Library, Writer, Artifacts & Export

### 16.1 Library

**Scope is personal uploads and saved/cited sources — not a browsable version of Eulen's built-in knowledge base.** The university/major-scoped retrieval corpus stays invisible infrastructure, queried during chat and never exposed as a thing to browse; surfacing "here is the corpus I draw from" would edge toward disclosing retrieval mechanics. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §4.2]**

Contents: personal uploads (lecture recordings, notes, scanned pages), saved sources/passages pinned out of a chat answer, and **imported reference-manager libraries**.

Organisation is **flat, searchable, taggable — search-first, not a folder tree.** **[DECIDED]**

**Reference-manager import is MVP scope on every tier.** **[DECIDED — `EULEN_UX_BLUEPRINT.md` §4.2, §10.2]** Implementation: **Zotero** and **Mendeley** via their OAuth-authorized Web APIs, and **EndNote** via file import (`.ris`/`.bib`/`.xml` export from the desktop client), since EndNote offers no comparable public sync API. Import is an async job creating `library_items` and `reference_import_records` (the per-student table, deliberately not the shared `source_records` of §10.7), deduplicated by DOI, then by normalised title+year, then by being the record already kept: a connected library's own item id, or a file's record sent again unchanged. A student's Zotero and Mendeley tokens are stored AES-256-GCM encrypted, removed on disconnect and with the account, and Mendeley's hourly access token is refreshed before use; a connection that the vendor has refused reports `reauthorization_required` rather than failing in a worker log, and a sync whose entries could not be saved on any attempt reports `save_failed` (**[DECIDED — founder, 2026-12-25; §32.148]**). Connecting runs `POST /{vendor}/connect` (bearer) → the vendor → `GET /{vendor}/callback`, which holds the sealed grant under a single-use handle and answers `303` to `<CLIENT_ORIGIN>/library/import?vendor=…&result=authorized&completion=…` (or `result=failed&reason=denied|expired|unavailable`), and the app's `POST /{vendor}/complete {completion}` (bearer) saves the connection — only for the student who started it, which is what keeps another person's grant out of their account (§32.53). An EndNote file import is a `reference_file_imports` row from the moment it is opened (`import_id`), finished by its job as `imported` with counts or `failed` with `unrecognised_file`, `digest_mismatch`, `upload_not_received` or `import_failed`, read at `GET /v1/reference-managers/endnote/imports/{id}` and as EndNote's `last_import`. **[DECIDED — the capability; ARCHITECTURE — §32.53 for the per-vendor mechanism]**

**Removal keeps; re-upload restores; erasure is an operator's.** A student's `DELETE /v1/library/items/{id}` is a removal (§4.6): nothing is destroyed, `POST /v1/library/items/{id}/restore` undoes it exactly — the item's `deleted_at` and, where it owns one, its document's — so the item is back in the list, its own read and retrieval (idempotent; another student's or an erased item is `not_found`; the app's "Undo" after a removal), and the same bytes uploaded again (`POST /v1/library/items/upload`, matched on `sha256` under the one-entry-per-file constraint) bring back the same item, document, chunks, vectors and citations, with no job, no OCR, no embedding and no charge. Storage is deduplicated across accounts — an upload is one content-addressed object (`att/<sha256>`, §4.3) however many students send it — but **processing is not shared across accounts, deliberately**: reusing another account's OCR and vectors would make "has anyone else uploaded this exact file?" answerable from how fast, and how cheaply, an upload became ready, which is a confirmation-of-file oracle over private material, and the OCR checkpoint is private to its document by design (§10.3.7). Every student sends their own copy of a file for the same reason (§4.3). A student's own re-upload, the case that recurs, already costs nothing. Genuine erasure exists for legitimate deletion requests only, and is run by an operator (§4.6). **[DECIDED — founder 2026-10-16]**

**What the Library route answers with, and how it is searched.** Every Library route answers with one item shape: `id`, `kind`, `title`, `tags`, `note`, `created_at`, `ingest_status`, `error_reason`, `bookmarked_document_id`; for an upload its `mime`, `bytes` and `page_count`; for a pinned passage `passage: {text, page, source_title, source_file}` — the saved words, the page of the source the passage starts on (the page a citation of it names; null for an unpaginated source), the source's title, and `source_file: {kind: library_item|attachment, id}` where the source is the student's own file they can open now (a live, ready Library upload or attachment of theirs — the predicate `GET /v1/citations/{id}/source` reads by), so a client can offer to read the passage there, else null; for an imported entry `reference: {authors, year, venue, doi, url, item_type}` from its `reference_import_records` row; `has_references`, whether `GET /v1/library/items/{id}/references` has a list to give; and `existing`, set only by the four saving doors (below). A page reads all of that in at most five queries whatever its size (`library.details`). `GET /v1/library/items/{id}` alone adds `url`, a presigned read of a `ready` upload's file signed for its owner only, as `GET /v1/attachments/{id}` does. `recordings=true` keeps audio and video uploads, `GET /v1/library/removed` lists the items removed most recently (at most 100), and `GET /v1/library/items/{id}/transcript` answers what is said in a recording as `{passages: [{starts_at_seconds, text}]}` (§32.141). `GET /v1/library/items` takes `query` (≤ 200 characters; a case-insensitive substring of the title, the note or any one tag, `%`/`_` literal), `tag` (one exact tag) and `kind` (repeatable), all narrowing together on the same `(created_at, id)` keyset pages; `GET /v1/library/tags` counts the tags on the student's live items, most used first, at most 200. `PATCH` changes `title` (trimmed, 1–200), `tags` and `note` — an absent field is kept, `note: null` or `""` clears it. `GET /v1/capabilities/library` publishes those bounds from the constants the routes check — `max_passage_length` among them — EndNote's file limits, and the storage allowance with what is in use (`accounts.storage`).

**A source or passage is saved once.** Bookmarking a document the student already has, or pinning a passage whose source chunk they already have pinned, answers `200` with that item — unchanged, `existing: true` — and one they removed is put back (`200`, `existing: false`); only a new item is `201`, and nothing is written or copied on the other two paths. Neither embeds or charges anything either, unless the item never got its vector (`eulen.workspace.indexing`). Serialised on (student, kind, target) with a transaction-scoped advisory lock (`library._already_saved`), not a unique index, because rows from before this rule may already hold duplicates. A pin is the whole cited chunk, so only a pinned passage whose own text is that chunk's answers a pin of it; a sentence of the chunk saved from the reader (below) does not. A passage saved from the reader is the same passage as an item of the student's from the same file whose text is equal in the reader's tolerant form (below) — a citation of that file pinned whole included — serialised per student and file. An upload of bytes already in the Library likewise answers with that item and `existing: true` (`false` for one created, or restored from a removal); its status stays `201`, because a browser client reads the body, not the code.

**A passage selected while reading the student's own file is saved as a pinned passage** (`POST /v1/library/items/passage`; frontend-driven enhancement, 2026-12-10). The body is `file: {kind: library_item|attachment, id}`, `page` (≥ 1), `text` (trimmed, 1–2,000 characters, `library.MAX_PASSAGE_CHARACTERS`) and the optional `tags` and `note` a pin takes; unknown fields are refused. The file must be the student's own live, ready Library upload or attachment (`library.own_file`, the predicate the citation's source route reads by) — anything else is `not_found` — and `page` within its pages where their number is known (`422 invalid_scope`, `details.code` `page_out_of_range`). **Only words the file holds are kept.** The selection is looked for in the file's current stored text on `page` and the pages either side, chunks in order with their overlap removed (`chat.attachment_context.reassemble`), compared in `knowledge.text.selection_form` — white space, the hyphens (so a line-end hyphenation in either text), the tatweel and invisible marks dropped, NFKD compatibility decomposition (ligatures, Arabic presentation forms), curly quotation marks read as straight; letters, digits, case, dashes and other punctuation must agree. That form is the reader's, not §10.12's: `comparable` stays the literal check citations get. An occurrence opening on `page` wins, then the first reaching it; one lying wholly on a neighbouring page, or anywhere else, is `422 passage_not_in_file` with copy, and nothing is written. A file with no pages is searched whole. What is saved is **the stored text that matched, not the client's string** — the words the file's citations quote and retrieval reads, without the viewer's artefacts — written exactly as a pin is (`library._copy_passage`: its own `user_upload` document holding one unpaginated chunk, embedded and charged as one `library_indexing` action), with `source_document_id` the file's document and `source_chunk_id` the chunk the match opens in, whose page is the `page` the Library shows. `201` new; `200` with the item (`existing: true`), or the removed one put back (`existing: false`), for the same passage of the same file, writing nothing, and charging nothing unless it never got its vector.

**The page a student was last on in each of their files is kept on the server** (`reading_positions`, migration 0080; frontend-driven enhancement, 2026-12-10), so a file opens where they left it on any device. `GET /v1/library/items/{id}/position` and `GET /v1/attachments/{id}/position` answer `{page, read_at}`, both null where none is stored; `PUT` on the same paths takes `{page ≥ 1, read_at}` (`read_at` with its offset; a naive time is refused) and answers what is stored after the write. **Last read wins**: one upsert whose update applies only where `read_at` is later than the stored one, so a device that syncs late does not move the student back and the answer tells the client whether its write won; a `read_at` more than two minutes ahead of the server (`reading.CLOCK_SKEW`) is stored as the moment it arrived. Owner-only by `library.own_file` (`not_found` otherwise); `page` past a known page count is `422 invalid_scope`, `page_out_of_range`. A reader saves a place once the student settles on a page, well inside §6.4's per-student limit, so the routes carry no limit of their own. One row per `(document_id, user_id)` — the file's document id is the Library item's or the attachment's own; `GET /v1/courses/{id}/reading-position` answers the place to continue in one course: the student's own ready upload filed under it that they read most recently, by `read_at`, in one statement; a file left on its last page, where its page count is known, is finished and passed over (§32.134). The account archive carries the rows (§25.4), account deletion keeps them as it keeps all of an account's data (§4.6), and an operator's erasure of a Library item deletes them with its document. The same write keeps the page itself in `page_reads`, once per page with when it was last read by the server's clock, and queues the count of the day's pages towards the streak (§17.2, §32.142); those rows are archived, kept and erased as the positions are.

Library items are `corpus_documents` of kind `user_upload` or `paper`, so a Library item is directly scopable in a turn (§10.6) with no separate retrieval path. The scope names the **item** the student sees: retrieval resolves a bookmark to the document it points at (and an upload, pinned passage or reference import to its own), and each rung steps aside as `scope_excluded` if it holds none of what was named. **A scope naming an item the student cannot use is refused when the turn is submitted** — `422 scope_unavailable`, `details.ids` echoing only the client's own unusable values, one answer whether the item does not exist, was deleted, is another student's, or is not cleared for use (`knowledge.scope.unavailable_scope_ids`, called from `conductor.submit`). An imported reference (`paper`, owned) is read by the student's own rung only when a turn names it, and only ever as its owner's.

### 16.2 Writer

**One surface, three sub-editors sharing one shell** — a rich-text document canvas, a lightweight spreadsheet grid, and a simple slide editor — sharing one navigation shell, one citation/grounding plumbing, and one drafts-with-you interaction model. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §4.3]**

**Tier gate: Idle gets the document canvas only. Plus, Pro and Max unlock all three sub-editors; Max adds higher throughput.** This resolves the one genuine contradiction the blueprint audit found between two documents both claiming authority, and both now state the same thing. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §4.3, §10.2; `AIMWARE_CONCEPT.md` §4.9.2; audit item 1]**

Backend model:

```
documents              id, user_id, kind enum('doc','sheet','slides'), title, content jsonb,
                       course_id null, updated_at, deleted_at null
document_feedback      id, user_id, document_id, version, revision_id, instructions null,
                       rubric_item_id null, rubric_title null, result jsonb null,
                       compared_with_id null, idempotency_key, created_at
document_revisions     id, document_id, content jsonb, created_at, origin enum('user','assistant'),
                       sequence, restored_from_revision_id null
document_edit_requests id, user_id, document_id, instruction, target jsonb,
                       status enum('pending','applied','refused','proposed','discarded'),
                       revision_id, error_reason, idempotency_key, proposed_content jsonb null,
                       base_version null, created_at
```

`content` is a structured JSON document model, never HTML and never a rendered blob — the same reasoning Track A applies to StreamField (`AIMWARE_BACKEND_ARCHITECTURE.md` §4.2): typed, structured content is what makes export, citation anchoring and diffing tractable. Revisions are append-only and every assistant-authored change is attributable and reversible, because Eulen **drafts with the student inline — suggestions and edits appear in the document, never a silent full replacement.** **[DECIDED — `EULEN_UX_BLUEPRINT.md` §4.3; ARCHITECTURE — §32.54 for the storage model]**

Inline citations in a document use the **same grounding mechanism as Chat** and the same `message_citations`-equivalent verification (§10.12), surfaced as an inline citation rather than a chat citation card. **[DECIDED]**

**As built, beyond the decided model above.** Three implementation facts follow from the decided constraint rather than adding to it, and are recorded here so the routes, the schema and the charge are legible:

- **A draft is charged as its own action, `writer_draft`** (§18.5; founder decision 2026-10-13), not as an agent-task run. What gates a draft is the plan (`entitlements.permits` on `writer_draft`), the *editor's* entitlement — `entitlements.writer`, which is Idle's for a `doc` and Plus's for a sheet or a deck (§10.8) — and the student's own window. `agent_tasks` is Max's alone (§14.1) and gates scheduled work, not writing. **Idle has the document canvas but not drafting into it**: since the founder's decision of 2026-11-11, Idle's one free session is a chat turn and every other metered action is a paid plan's (§32.110, `FREE_SESSION_ACTIONS`), so an Idle draft is refused `not_entitled`. `GET /v1/capabilities` publishes this as `writer_drafting`. The *call* still declares `Purpose.AGENT_TASK`: purpose classifies the shape of a call for §25.2's separability, and a draft is the same one-shot structured call an agent task makes — same effort dial, same stable prefix, same schema-append machinery. The action, not the purpose, is what says who pays and on what tier.
- **An assistant edit may be scoped to one region** — a `doc`'s block, a deck's slide, or an `A1:C10` rectangle of a tab — in which case the assistant answers with only that region and the region is merged into the document. The alternative, re-emitting the whole document to change one paragraph, is bounded by the model's output cap (a document over `drafting.WHOLE_DOCUMENT_CHARACTERS` cannot be rewritten in one answer at all) and produces a revision nobody can review as a change, which is what "attributable" is for. A region that answers outside the address it was given is refused: the address is the authorization for the edit.
- **Every assistant edit is a request row before it is a call** (`document_edit_requests`): the instruction in the student's own words, the region it was scoped to, the revision it produced or the reason it was refused, and the client's `Idempotency-Key`. `document_revisions.origin` says *that* the assistant wrote a change; this says *what was asked for*. It is also what makes a retried request one request rather than a second model call, which is a billing property as much as an idempotency one.

**Drafts the student reviews, an undo for a delete, and a history that says what each entry was** (frontend-driven enhancements, 2026-12-10, for the Writer delivery, `eulen-frontend` `docs/design/31-writer-architecture.md`; migration 0081). Each is additive to the contract; `POST …/drafts` keeps its behaviour, with the one correction below.

- **A draft may be a proposal.** `POST /v1/documents/{id}/proposals` takes the draft's own body (`instruction`, `target`, `skills`) and runs the draft's own path — the editor's tier and the plan's gate, one `writer_draft` hold and charge for the model call (charged when the call is made, because the call is the cost), the request row and its `Idempotency-Key`, and every check the write would make, citations against the corpus included (`writer.checked_content`) — but writes nothing: the document's content, version and history are unchanged. The answer is kept on the request row as the whole content the document would hold (`proposed_content`, canonical) beside the version it was made against (`base_version`), with status `proposed`, and returned as `201` `{id, document_id, status, instruction, target, base_version, content, applied_skills, created_at}`. A sibling route rather than a flag on `…/drafts`, so each route has one response type. A retry under its key is handed the same proposal in whatever state it has reached, with no second call or charge; a key that already names another request — a draft, or an ask about another document — is `422 invalid_scope` with `details.code` `idempotency_key_reused`, on either route.
- **Accepting.** `POST …/proposals/{proposal_id}/accept` (optional `If-Match`, optional body `{content}`) writes the proposal as one `origin=assistant` revision through `writer.update_document` — the size bound, the gate and the citations re-checked, because a source may be deleted between proposal and accept — and marks it `applied` with that `revision_id` in the same transaction; it answers the `DocumentResponse`. It is gated as `PATCH` is (a dormant sheet or deck refuses it) and charges nothing. Only a document still at the proposal's `base_version` (and at the `If-Match` version, where sent) accepts it; otherwise `409 version_conflict`, and the client offers to discard or ask again. With `content` the student accepted part of the change: it may hold only units — a document's blocks, a deck's slides, a spreadsheet's `(tab, address, cell)` entries and tab names — present in the document now or in the proposal, compared by canonical value (a whole float the same as the int it equals, since a browser sends `5.0` back as `5`; a boolean never the same as a number) and in any order (`writer_content.foreign_unit`); anything else is `422 invalid_scope` (`content_not_proposed`), so nothing the student had not saved and Eulen had not proposed reaches the history under Eulen's name. Accepting an accepted proposal answers with the document as it is; a discarded one is `422` (`proposal_discarded`). The document row and then the request row are locked, so concurrent accepts and discards run one after the other.
- **Discarding.** `POST …/proposals/{proposal_id}/discard` marks it `discarded` (`204`), idempotently; an accepted proposal is `422` (`proposal_applied`) — undoing it is a revert. Not tier-gated: declining writes nothing.
- **What is waiting.** `GET /v1/documents/{id}/proposals` lists the live document's `proposed` proposals, newest first, at most 20 (`drafting.OPEN_PROPOSALS_LIMIT`), so a reload restores an interrupted review. One whose `base_version` is behind the document is listed and can no longer be accepted. A proposal of a deleted document is neither listed nor acceptable (`404`).
- **A draft is written against the version it was asked of.** `POST …/drafts` merges the answer into the content read when the request arrived; a document the student saved while Eulen was answering now refuses the draft (`422 invalid_scope`, uncharged, recorded as `refused`) instead of the draft silently replacing their save.
- **A save's version check holds under concurrency.** Every write reads its document under a `FOR UPDATE` row lock (`writer.get_document(for_update=True)`: `PATCH`, a draft's write, a revert, an accept), so two saves carrying the same `If-Match` are one save and one `409`, rather than both passing the check on the same read.
- **Undoing a delete.** `POST /v1/documents/{id}/restore` clears `deleted_at` on the student's own document and answers the `DocumentResponse` — content, version and history as they were. A live document answers `200` with itself, so a retried undo is answered; one that is not theirs or never existed is `404`. Nothing purges a deleted document (§4.6; user content is kept indefinitely, `AIMWARE_CONCEPT.md` §4.17), so the undo has no window. Not tier-gated: a dormant sheet comes back as readable as it was.
- **An answer can be kept as a document** (§32.132). `POST /v1/documents/from-message {message_id}` makes a `doc` of a finished answer the person can read, with its formulas, diagrams and the citations that still resolve; it calls no model and is on every plan. Its title is the answer's first heading, else the conversation's.
- **The history is paged and attributed.** `GET /v1/documents/{id}/revisions` is cursor-paged (`limit`, `cursor`, the next page on `Link` and `X-Next-Cursor`, `services/pagination.py`) newest first by `(sequence, id)` — its own cursor (`pagination.SequenceCursor`), so one from another list is `422`. Each revision, there and on `GET …/revisions/{rid}`, carries `sequence`; `instruction`, the words of the earliest applied request naming an assistant revision (one extra query per page); and `restored_from`, the revision a revert restored (`document_revisions.restored_from_revision_id`, written by `writer.revert_to`; null for reverts made before 0077 — not backfilled, since inferring it from equal content would be a guess). Not a foreign key, for `generation_id`'s reason.

**Beside the rest of a student's work** (founder, 2026-12-23; §32.139, §32.140).

- **What a document can hold.** A `doc`'s blocks are headings, paragraphs, lists, quotations, tables, code, formulas and a bibliography; a run may be a formula or name a Library reference. All of them export (§16.4).
- **Feedback says things about a document and cannot change it.** `POST /v1/documents/{id}/feedback {instructions, rubric_item_id}` (`Idempotency-Key`) reads one version of a document of any kind, criterion by criterion: a level (`beginning`, `developing`, `good`, `strong`), a reason, points that quote the document, and a next step. It is one `writer_draft` hold and charge, gated as a draft is. `GET` on the same path lists what was given, newest first. A later version asked about with the same instructions and rubric is compared with the one before.
- **References are cited in a style by rule, never by a model.** `POST /v1/references/citations {item_ids, style, language}` writes the student's own Library references in APA, MLA, Chicago, Turabian, IEEE or Harvard, as they stand in a sentence and as an entry in a list. The client puts them in the document, whose content keeps the style and names each reference, so a change of style rewrites them.
- **A draft may be written from the student's own sources.** `source_ids` on a draft or a proposal names up to ten Library items; their passages are found as a chat turn scoped to them finds them, and are cited.
- **Filed, found, copied, brought back.** A document may name a `course_id`, and the list filters by it. `query` searches titles and what documents say. `POST /v1/documents/{id}/copy {title}` starts a new document from one. `GET /v1/documents/removed` lists what was deleted, to be restored.

### 16.3 Flashcards and quizzes

Flashcard and practice-question sets get a **lightweight, purpose-built review surface** — flip/reveal for cards, multiple-choice or short-answer for quizzes — living inside Library or Writer, never rendered as plain chat text. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §13.2]**

Backend: `card_sets` + `cards` with a typed shape per card kind, written by the student, generated from their material (`created_by=generated`) or produced by agent tasks (§14), recording the skills a generated set followed (§15), exported as CSV: question, answer, choices, explanation, source and page. A review is `card_set_attempts` (score, total and when) with `card_attempts` per card in it, and every review schedules the cards it covered (`card_schedules`, below).

**As built, the review surface's own record (§16.3, founder decision 2026-10-13).** A pass through a set is stored — `card_set_attempts` (score, total, when) and `card_attempts` (per card: what the student answered, and whether it was right) — so "which ones did I get right" is a query rather than a re-derivation, and a set can show its own history. Three consequences worth stating:

- **The verdict is computed once, at the attempt, and stored.** A card the student edits later must not retroactively change a score they have already been shown, which is why `card_attempts.correct` is a stored fact and not a comparison performed at read time.
- **A flashcard's verdict is the student's own report; a quiz card's is the server's.** That is what the two surfaces *are* — flip/reveal puts the answer on the back, so the student is the one who says whether they knew it; a checkable question is graded against the answer the set holds: a typed one leniently (casefolded, whitespace-collapsed, its closing punctuation trimmed) but exactly, and a chosen one as it is written, so `Aa` and `aa` can both be offered. A client cannot self-report a quiz card correct.
- **A retake is a pass scoped to one prior attempt's missed cards** (`card_set_attempts.retake_of_attempt_id`), on the same review route. The client names the attempt it is retaking; the scope is that attempt's stored `correct = false` cards and nothing else; every one of them must be answered and no card outside the scope may be; the answers are still graded here, against the same two verdict rules; and the new attempt's `score` is out of a `total` that is the *scope's* size rather than the set's. That is why `total` is recorded per attempt as "how many this attempt covered" and why `retake_of_attempt_id` is on the row — without it, a retake of two missed cards and a full pass through a two-card set would both read `2/2`. **The earlier attempt is never edited**: its verdicts stay a fact about what the student answered then. A prior attempt that is not this student's own attempt at this set does not exist (`not_found`), and one with nothing wrong on it is an empty scope (`invalid_scope`). Nothing here generates a new set — the only new surface is the scope the review already had to name. (Scheduling, which this decision originally left out, arrived with the schedule below.) **[ARCHITECTURE — 2026-10-19, founder decision 2026-10-19]**

**Generation is keyed, charged once, and charged as `writer_draft`** (§18.5; founder decision 2026-10-13) — the same action a draft holds, because it is the same kind of one-shot structured call and because `agent_tasks` (Max's alone, §14.1) is not the gate §16.3's "produced by skills" implies for a tier that has platform skills. A set carries an `idempotency_key`, unique per student: the client's `Idempotency-Key` on the route, and a run-derived key for an agent task's own set. Generation costs a model call, so a retry of a dropped request — or a redelivered run under §24.3's at-least-once delivery — is answered with the set the first attempt wrote rather than buying a second answer or storing a second, identical set. A set's `kind` is read off its cards rather than dictated and then checked: a set that disagreed with what it holds would be a lie the review surface is rendered from. **[ARCHITECTURE — §18.5 for the hold-and-charge it shares with every other call]**

**Generation reads the whole of its source** (founder instruction, 2026-12-22; §32.134). Material that fits the context budget (§8.1, counted in tokens) is one call. Longer material is divided at its own paragraphs, every section writes its share of the cards side by side, and one last call chooses the set and its title from all of them, so a book with more sections than cards asked for is still read to its end. One hold covers every call and is released whole on any failure; material the account cannot hold is refused before anything is spent, with the refusal any other action gives, and is never cut to a part.

**Before an exam** (§32.130). `GET /v1/card-reviews/exam/{exam_id}` returns the cards of the exam's course to go through first: those coming due before the exam, then those never started, interleaved across sets as the due queue is. Reviews are saved through `POST /v1/card-reviews` and scheduled by the same FSRS, which the exam's date does not alter. An exam with no course has no cards.

**A few minutes of study** (§32.143). `GET /v1/card-reviews/session` returns one review made of the queues above, each card once: the cards of the exams in the next 14 days, the nearest exam first; then those due; then those last answered wrong. With them comes the page to go on reading from, the student's most recent unfinished Library file. The app keeps the time; the server gives only the order. A lecturer's own exams are not put first, because they set them rather than sit them.

**What a card rests on** (§32.136). A generated card carries why its answer is right (`cards.explanation`) and the words of the source it rests on. The model supplies the words; the server finds them in the material it was given (`workspace/card_material.py`) and only then stores them, as the source writes them, with the page and the title they were found under. Words that are not there, or fewer than twelve characters of them, are stored as nothing, so a card never names a page its answer is not on. The file is offered as a link only while the student can open it; the words and the page stay when it is removed.

**A set can be made from some of a file's pages** — `page_from` and `page_to`, both or neither, on a Library item — and `source` says which. **A set of key terms** (`kind: "terms"`) is flashcards whose prompt is the term and whose answer is its meaning in that source: reviewed, scheduled and exported as any flashcard set is.

### 16.4 Artifacts and export

**Full export parity, every tier, not tier-gated.** **[DECIDED — `EULEN_UX_BLUEPRINT.md` §13.3]**

| Output | Produced by | Export |
|---|---|---|
| Grounded chat answer with inline citation | Chat | — (in-conversation) |
| Prose document | Writer | DOCX, PDF |
| Spreadsheet | Writer (Plus+) | CSV, XLSX |
| Slide deck | Writer (Plus+) | PDF, PPTX |
| Saved source / passage | Library | BibTeX, RIS |
| Deep research report | Chat / Deep Research | DOCX, PDF |
| Study plan / practice questions | Agent tasks | DOCX, PDF |
| Flashcards / quiz | Generation, agent tasks | CSV (question/answer pairs) |
| Recurring-monitoring digest | Agent tasks | — (in-product only) |
| Weekly study recap | Retention | Shareable card (§17.3) |
| Council deliberation + synthesis | Council | DOCX, PDF (synthesis only, by default) |
| Bibliography / citation list | Writer, Library | BibTeX, RIS |
| **Diagram** | Chat, Writer (§16.4.1) | SVG, PNG; embedded in DOCX/PDF/PPTX export |

**[DECIDED — `EULEN_UX_BLUEPRINT.md` §13.1; the diagram row added by founder decision, 2026-08-21]**

#### 16.4.1 Diagrams — generated as code, not as images

`EULEN_UX_BLUEPRINT.md` §14 left alternate-modality outputs open. That item is now settled in two parts: **diagrams are in scope, generated as code; podcast-style audio summaries are out of MVP scope.** **[DECIDED — founder, 2026-08-21]**

The model emits a **diagram specification in a text format** (Mermaid for flow/sequence/class/ER diagrams, and a constrained chart schema for plots), which the server draws. Three properties make this the cheap option and the reason it was chosen over image generation:

- **No new vendor in the answer path.** A diagram is output tokens from the model already serving every turn. Drawing it costs only Eulen's own diagram browser (§16.4.1.2), whose cost is that service's Railway usage rather than a per-use vendor charge, so a drawing is not charged to the student.
- **No vision-capable model is required**, so it does not touch the `[DECIDED]` provider/model pairing (§9.1) the way an image model or pixel-space reading would.
- **It stays inspectable and editable.** A diagram-as-code artifact can be corrected by the student, diffed in `document_revisions`, and re-rendered — an image cannot.

Backend responsibilities: validate the emitted specification against a schema before it reaches the client (a malformed diagram is a failed render, not a broken page); draw it server-side, as the pictures a client shows and as what an export embeds; and **apply the same RTL discipline as every other surface** — Arabic labels in a diagram need correct shaping and direction, and this is covered by §16.4's export acceptance tests rather than assumed. **[DERIVED — §22.1]**

##### 16.4.1.1 Where a diagram appears, and who draws it — as built

**[ARCHITECTURE — 2026-09-27]** One specification format, one validator (`eulen/services/diagrams.py`), and one renderer per family everywhere a student meets a diagram:

| Surface | How the diagram is held | Judged | Drawn |
|---|---|---|---|
| Chat, Council, Deep Research, agent-task results | A fenced block in the answer's Markdown, language `mermaid` or `chart` — the format region A's `DIAGRAMS` clause teaches every surface (`eulen/inference/prompt.py`) | Server-side, on the whole answer: `MessageResponse.diagrams` / `CouncilTakeResponse.diagrams`, and the `diagrams` SSE event before `done` | By the server: a client shows a block as its pictures (`POST /v1/diagrams/preview`) **only if its entry is `valid`**; every other block is shown as code |
| Writer documents and slides | A `DiagramBlock` — in a document's blocks, or as a slide's one `diagram` | On every write (`writer_content.validate`), and live by `POST /v1/diagrams/preview` | By the server, as in chat: the preview answers with the pictures |
| DOCX, PDF, PPTX exports | The same blocks; a report's fenced diagrams become `DiagramBlock`s (`workspace/export/message_content.py`) | At render | By the server, embedded as a picture — or, where there is none, as the diagram's labelled source |

**A malformed specification never reaches a client as a drawing.** In chat the text has already streamed by the time the answer can be judged whole, so the guarantee is carried by the judgment rather than by withholding the text: a block whose entry is `invalid` (with a typed `reason`) or `incomplete` (the answer stopped before the block closed) is shown as code, never drawn. A truncated diagram is `incomplete` even when what survived would parse, because it would draw a different diagram than the one the answer meant.

**Every diagram has exactly one renderer: the server.** **[DECIDED — founders, 2026-11-23]** A client never draws a diagram: there is no Mermaid, no Mermaid configuration and no chart code on any client. `POST /v1/diagrams/preview` judges one specification with the validator every write uses, draws it, and answers with its **pictures**: two PNGs drawn in the diagram browser (§16.4.1.2), one in each color scheme's palette, each a `data:` URL with its layout size in CSS pixels (`DiagramPictureSet`). Chat and Council carry only the judgment (`InlineDiagram`: `ordinal`, `format`, `status`, `reason`), and a client asks the preview for each valid block's pictures as it shows it; Writer asks as the student edits. The decisions behind the shape, each measured:

- **PNG, not SVG.** The words in a diagram are the server's: Chromium sets them in Noto Sans and Noto Naskh Arabic, installed in the diagram browser's image, shapes Arabic with its own text engine and runs each label the way its own words do, so a picture looks the same on every device. An SVG would name those faces and be set in whatever the student's device has, and Mermaid sizes each box around the text it measured, so the words would no longer fit their boxes. Charts were SVG with `font-family` text until now, so they depended on client fonts too; they are drawn the same way. WCAG's "image of text" does not cover text within a diagram, and the text alternative stays with the client, which holds the specification.
- **Two pictures, and the client picks.** A client shows the one for the color scheme its page is in, which may be its own appearance setting rather than the device's; an SVG's internal `prefers-color-scheme` follows the device in WebKit (measured 2026-11-23), so a single self-adapting image could disagree with the page. A picture cannot see `prefers-contrast`, so each scheme's colors already clear the more-contrast floors (`diagrams.PICTURE_NEUTRALS`), and forced colors does not repaint it, so the client keeps it on a plate of its own scheme's background (`eulen-frontend` `docs/design/06-color.md` §5.4). Both are drawn on a transparent ground.
- **Size.** Drawn at two device pixels per CSS pixel; a diagram larger than `MAX_PICTURE_PIXELS` at that scale is drawn at one, and one wider or taller than `MAX_PICTURE_SIDE` even then is `too_large`. A typical diagram's pair is a few to a few tens of kilobytes.
- **Cost, latency, timeouts and memory.** Each API process keeps one connection to the diagram browser and `PICTURE_PAGES` pages with Mermaid already loaded (`PictureRenderer`), so a picture costs the drawing alone — about 0.1 to 0.25 s a scheme — rather than a browser launch and a Mermaid load (about 1.3 s) each time. Waiting for a free page, connecting, and each step of a drawing are each bounded by `diagram_render_timeout_seconds`; a page whose draw fails, times out or is cancelled is closed with its context, and every page is replaced after `_PAGE_DRAWS` drawings. A connection that fails in any way — refused, unanswered or timed out — or a browser that breaks mid-drawing starts `_RECONNECT_SECONDS` during which requests answer at once, and the connection and the Playwright driver are both made anew after it; a drawing that only took too long closes its page and nothing more. Two requests for one diagram while it is drawn share the drawing. Each drawing's outcome, pictures or refusal, is kept in the process's memory (64 MB, least recently shown forgotten first) and never in Redis, which runs `noeviction`; each API replica keeps its own. A drawing counts against `diagram_render_rate_limit_per_hour` (1,200, §6.4); a remembered or shared one does not. Where no picture can be drawn now the answer is valid with `pictures: null` and `retry_after_seconds`, and the client shows the source and asks again then (§32.44). Mermaid's own parser refusing a specification is `malformed`, and one of Mermaid's own limits (`maxEdges`) `too_large`, each known only when it is drawn.
- **The page fetches nothing.** Every request the drawing page would make is refused, WebSockets included, so an image a label names can never send a browser on Eulen's private network to an address a specification chose.

**It is drawn in Eulen's colors** (`06-color.md` §5, copied exactly into `diagrams.CHART_COLORS`, `diagrams.NEUTRALS` and `diagrams.PICTURE_NEUTRALS`): a chart's first series is `color.brand`, and a diagram is drawn in the neutrals alone. **A specification's own colors are left out of what is drawn, never out of what is stored** **[DECIDED — founders, 2026-11-23]**: `diagrams.drawable` removes `style`, `classDef`, `linkStyle` and `cssClass` statements, the `class` statements and `:::` shorthands that apply a `classDef`, every `%%{ ... }%%` directive and every front matter key but its `title`, at render time only, for every picture and every export; the theme repaints the colors a specification can name without a statement (a sequence diagram's `rect` and `box`, markup inside a label). The stored specification is unchanged, and validation no longer refuses a directive, so a document holding one saves. An export embeds the light picture's drawing, deliberately: it is a document to print or share — a chart as vectors in PDF and rasterised in DOCX and PPTX (WeasyPrint and PDFium), Mermaid as the light PNG, and so is a chart with a word written from the right: WeasyPrint sets an SVG's text a letter at a time from the left, which breaks Arabic. **[ARCHITECTURE — 2026-11-23]**

**Mermaid has exactly one release: 11.17.2**, pinned in `diagrams.MERMAID_VERSION` and vendored byte-for-byte (`eulen/services/assets/mermaid.min.js`, MIT, identical to the npm tarball's `dist/mermaid.min.js`, integrity-checked on load). 12.0.0 (2026-09-10) re-lays out and recolours flowcharts, class and ER diagrams by default, so it is not adopted by drift: moving is a deliberate change of how every student's diagram looks, made in one place. `GET /v1/capabilities/diagrams` publishes what a client needs to recognise a diagram — the fence languages, the length bound, the chart kinds and the Mermaid kinds — and nothing to draw one with: the Mermaid pin, its npm integrity and the per-appearance `mermaid.initialize` arguments it published until 2026-11-23 were removed with the client drawing they served, before any client shipped against them.

**Slides.** A slide holds at most one diagram. Beside bullets, the body splits into two columns with the bullets first in the slide's reading direction — an Arabic slide puts them on the right. Alone, the diagram takes the whole body. PPTX and PDF apply one fitting rule (`diagrams.scale_to_fit`: down as far as the box needs, up no further than the resolution the picture was drawn at), and a PDF deck's page is PPTX's own 10 × 7.5 in slide.

##### 16.4.1.2 The diagram browser — selected 2026-09-27

Mermaid lays labels out as HTML inside `foreignObject`, which only a browser draws (WeasyPrint has no `foreignObject`, and Mermaid's SVG-text mode broke Arabic labels under the non-browser renderer tested), so an export's Mermaid diagram is drawn by a browser and embedded as the PNG it captured. **[ARCHITECTURE — decided 2026-09-27]** Since 2026-11-23 the same service draws every picture a client shows, charts included (§16.4.1.1): an export worker still takes a fresh browser per export, while each API process keeps one connection and a few pages open, and every page it draws on refuses every network request.

| Option | Finding | Disposition |
|---|---|---|
| **Playwright's own server, self-hosted on Railway** — `mcr.microsoft.com/playwright`, Apache-2.0 | Official, documented remote-browser path. A fresh browser per connection (per export). Secret-path endpoint, default mode refuses client launch arguments. Private network: no student content leaves the project. Exact release-match with the Python client, enforced by a test. Fonts under Eulen's control. Measured locally: 0.45 s to connect and launch, 0.8 s to load Mermaid, 0.2 s a diagram, 254 MB a browser | **Selected** |
| Browserless, hosted | $25–$350 a month in 30-second units (15–100 concurrent), three regions, CDP. A new vendor and cost line that would process students' content, and a render that depends on the public internet | Rejected |
| Browserless, self-hosted | SSPL-1.0; commercial use requires its paid licence | Excluded (§28) |
| Browserbase | $20 a month for 100 browser-hours, then $0.12 an hour, 25 concurrent; retains session data 7–30 days by plan. A new vendor processing students' content | Rejected |
| A bare Chromium container over CDP | Chrome's DevTools endpoint accepts only an IP or `localhost` as its `Host`, so it cannot be addressed by private DNS name; no authentication; one browser shared by every export | Rejected |

§32.70's constraint — no new vendor, no new cost line beyond what the feature needs — is what the self-hosted server satisfies and the hosted options do not: its cost is Railway usage for an idle Node process, a browser for the seconds an export draws, and one browser per API process kept for pictures.

**Production configuration.** Service `diagram-browser`, built from `deploy/diagram-browser/Dockerfile` by `deploy/diagram-browser/railway.json`: the Playwright image of the release `uv.lock` pins (1.65.1 at the time of writing), pinned by digest, `fonts-noto-core` and `tini` added, `serve.sh` starting `proxy.mjs`, which compares the request path against `DIAGRAM_BROWSER_TOKEN` in constant time and starts `playwright run-server --host 127.0.0.1 --port 3001 --max-clients 10` with no `--path` and without the token in its environment or argument list. No public domain. `DIAGRAM_BROWSER_TOKEN` is at least 32 URL-safe characters or the service refuses to start. `api` and `worker-long-running` set `DIAGRAM_RENDER_BROWSER_URL=ws://${{diagram-browser.RAILWAY_PRIVATE_DOMAIN}}:3000/${{diagram-browser.DIAGRAM_BROWSER_TOKEN}}` (`api` since 2026-11-23, for the pictures every client shows), which is redacted from every log line. **The credential is never an argument** (2026-10-23): `--path` put it in the server's argv, which `ps` and `/proc/<pid>/cmdline` expose to every process in the container. Mermaid is handed to the browser from the vendored file, so rendering needs no route to the internet. Observability: the worker logs each export's diagram count, how many were drawn and the seconds taken, and a warning with the exception when the browser is unreachable; `api` logs each picture pair drawn with its bytes and seconds, each refusal with its reason, and a warning with the exception when a drawing fails. **Unavailable is never an error** (§32.44): an export's Mermaid diagrams, and its charts with Arabic in them, then carry their labelled source, its other charts are unaffected, and a client shows every diagram it has no picture for as its source. §10.9's `BROWSER_CDP_URL` must never point at this service: that browser visits pages a turn chose on the open internet. Runbook: `OPERATIONS.md` §1.

**Audio summaries remain out of MVP scope**, named explicitly rather than left ambiguous. They would add a TTS vendor, a per-minute cost line, and an Arabic-parity problem — Arabic TTS quality is materially weaker than English, which collides directly with §22.1. **[DECIDED — founder, 2026-08-21, by selecting the cheaper option]**

Rendering: `python-docx`, `openpyxl`, `python-pptx`, and **WeasyPrint** for PDF via an HTML/CSS intermediate. WeasyPrint is chosen specifically because it shapes text through Pango/HarfBuzz, which is what makes correct Arabic glyph shaping and bidi reordering achievable at all; a naive PDF library with base-14 fonts has **no Arabic glyph coverage whatsoever**. **[ARCHITECTURE — §32.18; EVIDENCE — synthesis §1]**

**Arabic export correctness is an acceptance test, not an assumption.** DOCX, XLSX and PPTX writers emit markup, and RTL requires explicitly setting bidi paragraph and run properties — it does not happen by default. Every export format carries a test asserting correct shaping and direction for an Arabic sample, because §22.1 makes an Arabic export defect exactly as unacceptable as an English one. **[DERIVED — §22.1]**

**Which chat messages export.** A message is exportable when it is a report: a Deep Research run's write-up or an agent task's result posted to a thread, or a departure snapshot's copy of either. Every message a thread's read returns carries `report` — `deep_research`, `task_result` or null — decided by the same rule `POST /v1/exports` checks (`chat.service.reports_among`, one batch per read through `agent_reads()`), so a client offers Export exactly where it is accepted. The same batch carries a Deep Research report's run and its student, so the read sets `research_run_id` and the run's question, `research_query`, on that report for that student alone — the one reader its trail is shown to (§12.3) — and null for every other reader and on a task's result. **[DERIVED — lead under delegation, 2026-12-07]**

A Library item is exportable only while it is in the Library — a removed one is `not_found` — and several are exported as one BibTeX or RIS file with `subject_kind: "library_items"` and `subject_ids` (1–500 of the student's live items, in the order given, a repeated id once; any other id is `not_found`), one entry each exactly as the item exports on its own; every other kind names its one subject by `subject_id`, and naming it the other way is `422`. Exports render asynchronously into `exp/` (§4.3) and are delivered by presigned URL. **The URL downloads rather than opens**: it is signed with a `response-content-disposition` override, `attachment; filename="<ASCII name>.<ext>"; filename*=UTF-8''<percent-encoded name>.<ext>` (RFC 6266, RFC 8187), named by the subject's title as it is now — the report's question or task, the deliberation's question, the document's, Library item's or card set's title (a bibliography of several Library items has none, and is `Eulen export`) — with control, formatting and bidirectional characters, path separators, quotes and characters a file system refuses removed, whitespace collapsed, at most 80 characters cut on a whole letter, and `Eulen export` where nothing is left; Arabic is kept whole in `filename*`. **[DERIVED — lead under delegation, 2026-12-07]** Each is stored under its own row's name, so its lifetime is its own; the bucket deletes it after 7 days, and the API stops offering it a little sooner — `expires_at` on the response, then status `expired` (also when the file is gone for any reason) — and `POST /v1/exports/{id}/regenerate` renders it again under the same id. A row whose job was never dispatched or whose worker died is recovered by a scheduled sweep (`OPERATIONS.md`), so no export waits for ever. **Why an export failed, or was refused, is a stable code, never prose** (`eulen/workspace/exports.ExportErrorReason`, founder decision 2026-12-07): `error_reason` on a `failed` export, and `details.reason` on `POST /v1/exports`' and `/regenerate`'s `422 invalid_scope`, is one of a closed set — `subject_not_found` (the item was deleted, or stopped being the student's, between the request and the render; the code an account export uses for the same fact), `not_exportable` (§16.4 offers no such export: a format the subject does not come in, a chat answer or a student's own message, a deliberation with no synthesis yet, or a Writer document whose citation could not be verified at render), `layout_invalid` (a spreadsheet that cannot be laid out: a cell off the grid or given twice, or a tab larger than a CSV export writes) and `render_failed` (anything else, including the recovery sweep giving up after `MAX_ATTEMPTS`). The client words each code in the student's language (§22.1); the English case behind it is logged for operators and never returned. Migration 0071 converted the English stored before it.

**Bibliography extraction from an academic PDF** — turning a paper's reference list into BibTeX/RIS — uses **Grobid** (Apache-2.0), which is purpose-built for it at ~0.87–0.90 F1 on independent reference sets, also emits PDF coordinates (composing with §10.4), and is correctly scoped to scholarly-article input only, not textbooks. It runs as a small separate JVM service invoked by the ingestion worker. **[EVIDENCE + ARCHITECTURE — synthesis §2.18; §32.13]**

### 16.5 Study groups and shared threads

**In scope, Max-tier (the plan named Pro when this was decided — `EULEN_PLANS_AND_PRICING.md`, founder 2026-11-11: "Today's Pro is Max"), and flagged upstream as a genuine scope expansion.** The blueprint fixes the tier gate and the minimum requirements — a thread shared among more than one account, visible permissions, and a moderation posture — and explicitly defers the concrete permission model, invite mechanism, and usage-window question to the implementation phase. **[DECIDED — the scope and tier; `EULEN_UX_BLUEPRINT.md` §7.7]**

This document is that implementation phase, so it answers them. The permission model and the usage-attribution rule were this document's own decisions until **A4's review on 2026-09-29 ratified them, on the evidence in §32.55, and closed the question**; nothing in the table below is open:

| Question | Answer | Rationale |
|---|---|---|
| Who can create one | Only a Max student | **[DECIDED — founder, 2026-08-21]** Matches the stated tier gate. Decided as "Pro", the top plan then; that plan is Max since the founder decision of 2026-11-11 (`eulen/accounts/entitlements.py`'s `study_groups`) |
| Who can join | **Plus, Pro and Max, by invite. Idle is excluded.** | **[DECIDED — founder, 2026-08-21]** Membership requires a paid tier but not the creator's tier, so a group is reachable without every member paying for the creator's plan (`study_group_membership`) |
| Joining mechanism | **Invite-only.** No open enrolment, no discovery, no public groups | **[DECIDED — founder, 2026-08-21]** |
| Permissions | `owner` (manage, remove, delete), `contributor` (post), `reader` (read only). Roles are fixed at the invite and never change; ownership never transfers **[RATIFIED — A4, 2026-09-29]** | The minimum the blueprint names, and no more. A reader who should post is removed and re-invited as a contributor, which costs them nothing — a reader has written nothing and holds no thread. A demotion is ruled out because a thread's creator always posts in it (§16.5.1) |
| Invite | A single-use, expiring signed token; no open link. **Redemption is decided under the group's row lock**, so one invite admits one student however many requests carry it. The owner lists the invites still open and **revokes** one that has not been redeemed. Whoever holds a token may **preview** it first — the group's name, its owner's name, how many are in it, the role and the expiry, and whether they are in it already; never the group's id — which reads and never writes, needs no plan (an Idle holder sees what it is; joining tells them it needs a plan) and answers every wrong token `not_found`, exactly as joining does. **A member redeeming an invite into their own group is refused `already_member` (`409`) naming the group, and nothing is redeemed**; a member previewing one sees it with `already_member` set, whatever state the invite is in | An open link makes a private study thread world-readable on one leak; a token sent to the wrong person must stop working now, not at its expiry. The token travels in a request body, never a URL, so it stays out of logs; it is 32 random bytes nobody types, so the per-account limit on every request is all a guesser meets, where §19.6's hand-typed activation key needs a limiter of its own. A member told "this invite is not valid" would go looking for another one; told where the group is, they go to it |
| **Usage attribution** | **Each participant's own turns draw against their own windows and their own entitlements** — no pooling, no cross-subsidy, no sponsor mode **[RATIFIED — A4, 2026-09-29; §32.55]** | Pooling would let one student's window be drained by others, and would make a hard block arrive for reasons the blocked student cannot see or control — which the disclosed-limits principle forbids. It would also break the per-account closed-form worst case (§18.1, §18.5) that sizes every window to half its tier's price: with *N* members on one wallet that bound becomes *N* times larger |
| Bounds | An account owns at most **10** live groups (`study_group_max_owned`); a group has at most **50 seats** (`study_group_max_members`) — its members, the owner included, plus the invites still open — counted under the group's lock, so the last seat is taken once. Refused `study_group_limit` and `study_group_full`, typed, before anything is written **[ARCHITECTURE — A4]** | Nothing else stops one account minting groups and invites without end. 50 is the participant count a shared turn's conversation block names in full, so nobody in a group at its limit is left out of what the model is told |
| Capability inside a shared thread | Each turn is evaluated against the *acting* participant's entitlements | Follows directly from the line above; a Plus participant simply cannot trigger Max-only capability in someone else's thread |
| An Idle student holding an invite | The invite cannot be redeemed; the API refuses with an entitlement error naming the requirement | **[DERIVED]** from the Idle exclusion. A participant who later drops to Idle is suspended from the group under §19.5's pause-not-delete rule and restored on re-upgrade |
| Moderation | Report → owner removal, plus the same content safety as any other content | The minimum posture the blueprint requires |

**[ARCHITECTURE — §32.55]**

#### 16.5.1 The shared thread, as built

A shared thread is an **ordinary thread with more than one participant** — `threads.shared_thread_id` names the group, `messages.author_user_id` names who wrote each message, and nothing models a second kind of conversation. The mechanics below close the gap `EULEN_BACKEND_IMPLEMENTATION_PLAN.md` §14 recorded on 2026-09-24. **[ARCHITECTURE — §32.55; founder decisions 2026-09-26 where marked]**

| Question | Answer | Rationale |
|---|---|---|
| How a thread is shared | Its **creator** shares one of their own threads through a group they are a `contributor` or `owner` of; one group at a time; idempotent. Everything already in it becomes readable to every member | Sharing is posting to the group, so it takes the posting role. Moving a thread between groups silently would end one group's access without anyone in it deciding that |
| Unsharing | The thread's creator, or the group's owner ("manage"). The messages stay in the thread, readable by its creator; every other participant who took part in it keeps a snapshot (below) | The creator decides what they publish; the owner decides what is in their group |
| Who reads, who posts | Every member reads. The creator and any `contributor` or `owner` post — a turn, an edit, an alternative answer, or a Deep Research run. A `reader` who tries is told their role (`read_only`), not their plan | §16.5's permission table. A reader's limit is the role they were invited at, so plan copy would be untrue |
| Whose words | **Only a message's author edits or regenerates it**; both re-send the author's words as a new turn, and anyone else doing so would put words in their mouth. A message may be hidden (§7.4) by its author, the thread's creator, or the group's owner | Authorship is what a shared thread adds; moderation reaches content as well as membership |
| The live gate | Every group action that *adds* — reading, posting, sharing, reporting, inviting — requires the actor's **current** `study_group_membership`, computed per request (§32.58) and asked again while a stream is open, which ends once the answer is no. A suspended participant is refused with `not_entitled` and restored on re-upgrade with nothing stored. Actions that only *take away* — leaving, removing, unsharing, hiding, deleting, resolving a report — are never gated. A creator always **reads** their own thread; posting to a shared one is group participation and is gated like anyone's | §16.5's suspension rule under §19.5's pause-not-delete. A suspended owner must still be able to moderate, and a suspended member to leave |
| What the model is told | Region B of a shared turn opens with the conversation block: the group, every participant under the name the group already sees them by (their own `display_name`, else a stable "member N (no name set)"), their role, who started the thread and who is asking now. Every earlier student message carries `[from <name>]`. The asker's own profile follows in a separate block **marked private to them**, with the instruction to shape the answer by it and never state or hint at it **[DECIDED — founder, 2026-09-26]** | Without it the model reads every student message as the asker's and answers one member with another's words; the profile makes a better answer, and the group can read the answer but not the prompt |
| Reasoning traces | A turn's reasoning trace is shown **to its author alone** — in the thread read and in the live stream — and never to other participants | A trace is where a model restates its context, and the asker's context includes what is private to them |
| Private context in a shared answer | **None.** A turn in a shared thread injects no memory, and the personal-material rung reads the student's own uploads only where an explicit scope names one (recorded as `not_checked_reason = shared_thread` otherwise). A Deep Research run reporting into a shared thread searches the same way. The profile's university and major still steer retrieval **[DECIDED — founder, 2026-09-26]** | The answer is read by the whole group; automatic retrieval would publish a student's private upload, and memory would publish what Eulen knows about them. An explicit scope is the student bringing their own material to the group |
| Memory and titles | §11.3's judge files a fact in the **author's** memory, replaying that message's own lineage rather than the thread's active path; the title call is attributed to the participant whose turn's reservation paid for it | Filing one student's words in another's memory would be a poisoning path between students; the post-turn calls are charged to the payer's retention, not the creator's |
| Concurrency | Every append to a thread takes the thread's row lock and reads the tip of the active path — or of the branch the sender chose to continue (§7.3) — under it, so two participants sending at once extend the conversation instead of forking it. Every write that changes a group's membership or what is shared into it takes the group's row lock, and one that shares or unshares a thread takes the thread's after it and reads the thread again. A join takes the student's own row before the group, as the deletion of their account does, so a deleted account keeps no seat. Groups are locked before threads, and several groups in the order of their ids (an account leaving them all), so no two of these writes wait for each other | Without the first, simultaneous turns fork silently (§7.3); without the second, a share could land after the removal that should have undone it, and of two shares at once the later would take the thread out of the group that had just received it |
| Leaving and removal | Any member but the owner leaves by removing themselves; the owner removes anyone else. **The departing member's shared threads become private** — a creator can always post in their own thread, so a removed member would otherwise keep speaking to the group. Their messages in other threads stay, as theirs. **Nothing a member has running delays their removal** | The owner cannot leave: ownership has no succession, and deleting the group is the owner's way out. A removal that waited on a member's turn would let that member hold moderation hostage |
| Departure snapshots | Whoever loses access to a shared thread they **took part in** — wrote in, have a turn running in, or are paying for Deep Research still to land in — keeps an **exact private copy** of it as of that instant (`threads.snapshot_of_thread_id`): the same path, branches, authors, timestamps, skills and verified sources; a hidden message keeps its place without its words; another participant's answer still being written is hidden as of the departure; a reasoning trace survives only on their own answers. A reader who wrote nothing gets no copy. Whatever they still had queued there is withdrawn (`access_ended`), never charged **[DECIDED — founder, 2026-09-26]** | What a student put into a conversation stays theirs; what they could not see does not become theirs by leaving |
| Paid work follows its payer | A departing participant's own turn still running **completes into their copy** as well. A Deep Research report finished after its payer lost access lands in their copy — or, where they have none or have since shared it, a new private thread — never in front of a group they left (`chat.service.deliver`); `GET /v1/deep-research/{id}` names the thread it is in **[DECIDED — founder, 2026-09-26]** | Access ending is not a reason to lose paid work, nor to hand it to someone else |
| Artifacts | **Whoever can read a report may export it**, including a copied one, which is recognised as the report it copies. **Whoever can read an answer may pin its sources** to their Library — except a passage from another student's own upload, which pinning would copy out of a document its owner never showed them | Export renders what the student can already read; a pin copies a whole passage, not the span the group saw |
| Dashboard and recap | A shared thread a student has written in, in a group they are still in, is one of their recent conversations; the recap's topics are the threads **they** wrote in that week, wherever | A week spent studying with a group is a week of study; what others wrote in a student's thread is not the student's activity |
| Deletion | The owner deletes the group: a flag (`study_groups.deleted_at`), not a row deletion; every thread shared through it becomes private; memberships, invites and reports are retained; an outstanding invite no longer redeems. Idempotent | Nothing a student does destroys a row (§4.6), and a report must outlive the group it was filed in for an abuse investigation to find it |
| Reports | A member reports someone else's visible message in one of the group's shared threads, with an optional note; one report per member per message. **The owner alone** reads them and resolves each by removing the member (which closes every open report against them as `member_removed`) or dismissing it. **No notification is raised** — §17.4's six categories are decided; the owner's own group listing carries the count of open reports. Each report carries the reported message's words and its thread's title **where the owner may read them now through the thread routes** — null where the message is hidden (§7.4), the thread is no longer one they may read (unshared, or the live gate refuses a suspended owner a shared thread), or the thread is untitled; the reporter's own `POST` answers the same, as the reporter may read them. Building reports is a founder decision of 2026-09-26; raising no notification is **[DERIVED — §17.4]** | §16.5's report → owner removal, without reopening a decided enum. An owner shown only ids must go hunting for what they are asked to judge; shown no more than the thread read would show them, a report discloses nothing new |
| Member names | The member list carries each member's own `display_name` (null where they set none); soft-deleted accounts are omitted **[DECIDED — founder, 2026-09-26]** | Authorship is unreadable as bare ids; §4.6 hides a deleted account from every response |
| Account deletion | **Deleting an account is leaving.** In the transaction that marks the account deleted, it leaves every group it is in as a member does (its shared threads become private; everyone who took part in one keeps their copy), and **every group it owns is deleted as the owner's deletion is**. A deleted account's scheduled agent tasks end with it at their next occurrence — skipped, and the task cancelled — instead of spending an account nobody can read **[DERIVED — A4, 2026-09-29]** | Ownership has no succession, so a group whose owner was deleted would be one nobody can moderate: reports never read, invites never withdrawn. That is the reason the owner cannot leave, and deleting the account is the same exit. `accounts` cannot import the package that owns groups, so the departure is a hook registered where the application is assembled (`eulen/main.py`), run inside `soft_delete`'s own transaction — both writes happen or neither does |
| History | Every change to **who is in a group and what is shared into it** — created, invited, invite revoked, joined, left, removed, thread shared, thread unshared, card set shared, card set unshared, deleted — writes an append-only `study_group_events` row (actor, subject, thread or card set, role) in the same transaction as the change. Never updated or deleted. The owner's settings — the group's name and the steering setting — are neither, and are not recorded **[ARCHITECTURE — A4]** | A leaving member's `study_group_members` row is deleted, because access is decided by its presence; without a history, *who was in the group, who invited them and who took them out* would go with it — exactly what an abuse investigation asks (§25.4). A row kept behind as "ended" would be one more predicate in every access query in two packages. It raises no notification (§17.4) |

Routes: `GET /v1/study-groups` (the caller's groups, their role, the steering setting, and — for the owner — open reports), `GET /v1/study-groups/{id}/invites` and `DELETE /v1/study-groups/{id}/invites/{invite_id}` (the owner's open invites, never their tokens, and revoking one), `POST /v1/study-groups/invites/preview` (what a token is an invite to, before joining), `POST /v1/study-groups/join` (`already_member` for a member), `PATCH /v1/study-groups/{id}` (the owner's `name` and `members_may_steer_others`, §7.9 — either or both), `DELETE /v1/study-groups/{id}`, `GET /v1/study-groups/{id}/threads` (cursor-paginated), `PUT`/`DELETE /v1/study-groups/{id}/threads/{thread_id}`, `POST`/`GET /v1/study-groups/{id}/reports`, `POST /v1/study-groups/{id}/reports/{report_id}/dismiss`, and `DELETE /v1/study-groups/{id}/members/{user_id}` for both removal and leaving. The thread and message routes of §26.2 serve every participant, not only a thread's creator.

#### 16.5.2 Shared card sets

A member shares one of **their own card sets** with a group (`study_group_card_sets`, §32.143). The rules are the shared thread's wherever a set has the same question.

| Question | Answer | Rationale |
|---|---|---|
| Who shares, who takes back | A `contributor` or the owner shares a set of their own, with as many groups as they are in. Whoever shared it, or the group's owner, takes it back | §16.5.1's sharing and unsharing rules. A thread belongs to one group because people talk in it; nobody writes in a shared set |
| What members do with it | **Read its cards, and take a copy to study.** Every role may, a `reader` included. The copy is an ordinary set of the member's own | A schedule and an answer belong to whoever is studying (§16.3). Studying in the owner's set would mix one person's memory with another's |
| What a copy follows | Nothing. Later changes to the original, its removal from the group, and the member leaving all leave the copy as it is | A set that changed under someone's review would change what their answers were about |
| What the group never sees | The words a card rests on, the file and page they are in, the set's source and its course, and the owner's schedule and answers | They are the owner's private material and record. What the cards ask and answer is what was shared |
| Leaving, removal, deletion | The departing member's shares end with their membership, and every share ends with the group. Deleting a set ends its shares | §16.5.1's departure rule |
| The live gate | Sharing, reading and copying need `study_group_membership` now; taking back never does | §16.5.1's live gate |

Routes: `GET /v1/study-groups/{id}/card-sets` (cursor-paginated), `PUT`/`DELETE /v1/study-groups/{id}/card-sets/{card_set_id}`, `GET /v1/study-groups/{id}/card-sets/{card_set_id}/cards`, `POST /v1/study-groups/{id}/card-sets/{card_set_id}/copy` (`Idempotency-Key`), and `GET /v1/card-sets/{id}/study-groups` for the groups a set of the caller's is shared with. `agent` owns the groups and `workspace` the cards, so the routes reach the cards through the `GroupCardSets` port (D3(a)).


### 16.6 The people in a study group: pictures and presence

A study group is people, and people are recognised by face and by whether they are around. Each member is shown with a picture — their own, else their identity provider's, else the initials of their name — and with a presence: online, away, busy or offline. **[ARCHITECTURE — founder instruction of 2026-12-03 to build pictures and backend-managed presence; the decisions below were taken under it and are recorded for the founders' review]**

**Who sees what.** A student's picture and presence are shown to the people who share at least one live study group with them, and to themselves — the same people who see their name in a member list (§16.5) — and to nobody else: not institution administrators, not former members, not anyone with a picture's id. A viewer whose plan has paused study groups sees only themselves, under §16.5's live gate. A deleted account shares nothing with anyone (§4.6). Every other response names a person by id only, and a client shows that person by the member list, as it already does for their name.

| Question | Answer | Rationale |
|---|---|---|
| Which picture is shown | The student's upload; else the picture their identity provider supplied; else none, and the client draws initials from `display_name` | The founders' instruction: the provider's picture by default, initials otherwise |
| What an upload may be | JPEG, PNG or WebP, decided by its bytes; at most `picture_max_bytes` (10 MB); at most 50 megapixels for a JPEG, which is decoded at a reduced scale, and 16 for a PNG or WebP, which is decoded whole; at least 64 px on its shorter side. Never SVG, GIF, HEIC or anything else. Limits published by `GET /v1/capabilities/pictures` | A picture is untrusted input, and these three are the raster formats every supported browser can produce from a photograph; the decoder for each is mature and bounded |
| What is stored | Only pixels Eulen wrote: decoded, oriented, converted to sRGB, center-cropped, and re-encoded as WebP at 96, 192 and 384 px. The original — its EXIF (camera, time, GPS), XMP, comments, any trailing payload — is never stored or served | Stripping by re-encoding is the only way to be sure nothing of the original survives; a polyglot has nothing left to say once only its pixels are kept. The three sizes cover every avatar the client draws at 1×–3× |
| Where | Object storage under `pic/<picture id>/<size>` (§4.3), named by a `profile_pictures` row: at most one per account and source (upload, provider). A replacement is a new row and a new id; the old objects are deleted once it has committed | An id names the same pixels forever, so a client may cache them indefinitely and never needs to ask whether a picture changed |
| How it is served | `GET /v1/pictures/{id}?size=…`, with the bearer token, as `image/webp`, `Cache-Control: private, no-cache` with an `ETag`, answering `304` to a client that holds the bytes — a copy is never stale, but a picture can stop being the viewer's to see, so it is never shown again without asking; anyone it is not for gets `not_found`, exactly as an id naming nothing. The client turns the bytes into a `blob:` URL | The client's content policy admits images only from itself, `data:` and `blob:` (`eulen-frontend` `FRONTEND_TECH_STACK.md` §8.2); a presigned bucket URL would need the policy widened and would make a picture reachable by URL without the authorization check |
| The provider's picture | Read from the verified token's `user_metadata` (`avatar_url`, then `picture`), `https` only. Fetched by a worker job when an account first presents an address — at its first request, and after a sign-in that brings a new one — never on the request itself. **Never handed to a client**. Fetched only from `provider_picture_hosts` (Google's, Facebook's and X's image hosts), through §21.4's SSRF guard with the resolved address pinned, every redirect re-admitted and re-pinned (at most three), no proxy, 5 MB, one time limit; then re-encoded exactly as an upload. A failure that may pass is retried; one that cannot is given up and logged | Hotlinking would tell a third party who looks at whom, and break the content policy. The address is a URL somebody else chose |
| Removal | `DELETE /v1/me/picture` removes the picture shown: the upload, after which the provider's shows; or the provider's, which is then never fetched again for this account (`provider_picture_removed_at`) | A student who removed the provider's picture chose initials; the next sign-in is not a reason to undo that |
| The name initials come from | `users.display_name`, which at sign-up takes the name the identity provider gives (`full_name`, `name`) when there is one; the student changes or clears it like any other profile field, and later sign-ins never overwrite it | Without a name there are no initials, only a person icon; the provider's name is what the student already uses |
| Limits | Uploads: `picture_upload_rate_limit_per_hour` (30) per account. Each is decoded on a worker thread, one at a time per process, and shrunk straight after decoding, so one full-size copy is the most it holds: about 70 MB for a PNG at the limit, 125 MB with transparency, 240 MB for a WebP, under 20 MB for any JPEG (measured) | Re-encoding is CPU and memory a script could otherwise spend as fast as the per-minute limit allows; a 160 KB PNG of one colour can declare 50 megapixels, and decoded in parallel such files would take a process, and every stream it serves, down |

**Moderation** (`agent.admin`, on the signed `/internal/v1/admin` surface §19.6 opened; every change names the operator and the evidence, recorded in `picture_moderations`):

| Act | What it does |
|---|---|
| `POST …/accounts/{id}/picture/remove` | Removes every picture the account holds — upload and provider's — and deletes their objects; the account shows initials. The provider's address is kept, so the same picture is not fetched again. Everyone who may see the account, its own sessions included, is sent a `picture` event at once, and the removed ids answer `not_found` from that moment, a revalidating client included. Repeated, it changes and records nothing |
| `POST …/picture/suspend` | Sets `users.picture_suspended_at`: uploads are refused with `picture_suspended` (`403`, in the account's language, checked before the body is read and again under the row lock), and the provider's picture is neither offered nor stored. Removes nothing by itself; the student may still remove their own. `GET /v1/me` says `picture_suspended`. Idempotent |
| `POST …/picture/restore` | Clears the suspension; nothing else changes. Idempotent |
| `GET …/accounts/{id}/picture` | What the account holds, its suspension and every act, newest first |

The record and the suspension are in the account's export, and go with the account when it is deleted. An unknown or deleted account is `404`; an unsigned request `401`, before its body is read.

**Decided by the lead, 2026-12-03, revisitable by the founders.** The `invisible` mode, and presence on by default but shown only to group co-members; `display_name` taken from the identity provider's name at sign-up only; pictures centre-cropped, with no crop control; PNG and WebP capped at 16 megapixels (JPEG at 50); a closed tab shown offline about 35 seconds later (the server notices at its next keep-alive, then the 20-second grace); busy drawn in the failure red **and** with a shape of its own, so it never rests on colour (`eulen-frontend` `components/Avatar.md`).

**Presence is computed by the server** (`agent.presence`). A *session* is a client holding `GET /v1/presence/stream` open; while it does it holds a 45-second lease it renews every 15 seconds. A session reports activity — the student typing, pointing, scrolling or returning to the page — with `POST /v1/presence/activity`, at most once a minute. The student chooses a *mode* with `PUT /v1/me/presence`, stored on the account (`users.presence_mode`):

| Live sessions | Mode | Last activity | Shown as |
|---|---|---|---|
| none | any | any | offline |
| one or more | invisible | any | offline |
| one or more | busy | any | busy |
| one or more | automatic | within `presence_away_after_seconds` (10 minutes) | online |
| one or more | automatic | longer ago | away |

- **Busy only while connected**: "here, but not to be interrupted" is untrue of someone who is not here.
- **Invisible** is offered so that showing presence is the student's choice, not a condition of studying with others: presence reveals when someone is studying, which is personal. It is offline to everyone, and the student's own sessions are told their mode so their interface can say "you appear offline". **[DECIDED — lead, 2026-12-03, revisitable by the founders: the mode exists, and presence is on by default, shown only to group co-members.]**
- **Several tabs and devices are several leases**; the student is offline when the last has gone. A closed session keeps the student present for a 20-second grace, so a reload, a dropped connection or a deploy reconnects without a flash of "offline"; a vanished one (a crashed browser, a closed laptop, a killed server) stops renewing and its lease runs out.
- **One atomic step decides** (a Lua script on Redis's own clock): it applies the session's change, decides the state, records the next instant the state could change by itself, and compares with the state last shown. Only real changes are published, each with a **version** that only grows, so a client applying changes that raced across two servers keeps the newest. Someone with no last shown state is offline to everyone already, so a hidden student who connects changes nothing and nobody is told that they did; a choice of mode is always told, so one made after Redis lost that state still hides them. Time-driven changes are found by a sweep every API process runs every two seconds, each person claimed by exactly one process.
- **Delivery**: a change is written to a Redis Stream per viewer — the person themselves and everyone who shares a live group with them — trimmed to about 500 entries and kept for an hour, and followed through §7.5's `StreamHub`. A client reconnects with `Last-Event-ID`: if the inbox still vouches for it, the client receives exactly what it missed; otherwise — trimmed, expired, flushed, malformed — the stream opens with a `presence_snapshot` of everyone the viewer may see, carrying the inbox position it is current as of. `GET /v1/presence` returns the same snapshot, and every member list carries each member's presence and version.
- **Redis holds nothing durable here** (§4.4's sixth role). The mode's system of record is the column; Redis mirrors it for the step, and a missing mirror is read as invisible, never automatic. Only a mode choice writes over the mirror, under the account's row lock and from the row as committed, so two choices racing leave Redis where the database is; a session connecting only fills a missing mirror, and one renewing after Redis lost it refills it from the row, never from what the session knew when it opened. Leases, activity and the last shown state are facts about the last minute. A change that was decided but could not be published is put back and published again a second later.
- **Who a viewer may see can change while their stream is open.** A study group gaining or losing a member, or a viewer's plan starting or stopping to include study groups, writes a `presence_refresh` marker to each affected viewer's inbox; every stream of theirs answers it with a fresh `presence_snapshot` carrying the marker's position, and a stream resuming from before it replays it. An open stream also reads the viewer's plan, mode and account again every minute, and ends if the account is gone.
- **Deletion**: the account's presence ends with it, and everyone who could see it is told it is offline (§4.6).

**What is not built.** A student's own change of picture is not pushed, only an operator's removal: a client sees the new picture with its next member list. It is not needed for correctness, since a picture id is immutable.

---

## 17. Dashboard, Streak, Recap & Notifications

### 17.1 Dashboard

Not included on Idle, basic on Plus and Pro, full on Max. Widgets: streak, usage-window remaining, recent threads, weekly recap, upcoming exams (Plus+); upcoming deadlines and agent-task results (Max only) — every surfaced task result, whichever kind of task produced it, not recurring monitoring only (founder decision D18, 2026-12-10; `agent.queries.monitored_results` filters on `surfaced`, never on the task's kind). **[DECIDED — §4.9.2; `EULEN_UX_BLUEPRINT.md` §4.4]** The suggested-skill widget is withdrawn: it offered community skills, which no longer exist, and a suggestion with nothing real behind it is what §17.1 rules out (founder, 2026-11-12, §32.112).

**Idle's Dashboard is absent for a reason that binds the backend**: until agent tasks and a real usage history exist there is nothing genuine to put on it, and an empty dashboard would violate the never-fabricate line. The backend therefore **returns no dashboard payload at all for Idle** rather than an empty one. **[DECIDED + DERIVED]**

Widget data reads from pre-materialised Tinybird rollups with a **documented staleness bound** (target: ≤5 minutes) — except the usage-window widget, which reads live bucket state from Redis/Postgres, because a stale remaining-credits number would defeat the entire purpose of disclosing limits before they are hit (§18.8). **[ARCHITECTURE — §32.23]**

**What the Dashboard carries for "continue where you left off", review and study days** (frontend-driven enhancements, 2026-12-10; migration 0077). Each is additive to the contract.

- **Recent threads are the most recently active**, ordered by `last_activity_at` then `id`, newest first — the thread list's own order (§26.2; founder decision, 2026-12-05) — and each card carries `last_activity_at` beside `created_at`. An old conversation the student came back to yesterday is where they left off; a newer one they opened and left is not. Inclusion is unchanged: their own threads and the shared threads of groups they are still in that they have written in, archived excluded, five at most.
- **`upcoming_exams`** (basic and full): the exam dates the person saved that are still ahead, soonest first, at most five (§32.130). A preparation for the same course on the same day is left out of `upcoming_deadlines`, so one exam is one entry. **`upcoming_deadlines`** (full) keeps a preparation until its deadline passes, including once it has run and is completed; an ended one is gone at once.
- **`cards_due`** (basic and full): the cards due now across every set, exactly `GET /v1/card-reviews/due`'s `total_due` at the same instant — one definition of "due" (`workspace.cards.due_total`), which the review queue counts with too. `0` is a number, never an absent widget: nothing to review is a true answer. `retention` reaches it through the `DueCards` port the Dashboard declares, which `eulen/main.py` fills with `workspace.cards.DueCards` (D3(a)), because the two blocks sit side by side in the layer contract.
- **`activity: {today, since, days}`** (basic and full), for a chart of the days studied week by week: `today` is the student's own date in the zone their streak is counted in (§17.2: `users.timezone`, UTC where none), `since` is `today` minus 62 days, and `days` are the days in `[since, today]` with a qualifying turn, oldest first, read from the daily roll the streak reads. The window holds the week in progress and the eight whole weeks before it — together at most 62 days back (`dashboard.STUDY_DAYS`); a client may chart fewer (the web app charts the week in progress and the seven before it). **A week is Monday to Sunday, as the recap's is** (§17.3), whichever day the interface's calendars start on, so the chart and the recap give one week one number of days (§32.142). **Days only, never turn counts**: the widget says whether the student studied, not how much.
- **`study_record: {longest_streak, study_days, milestones: [{days, reached_on}]}`** (basic and full; §32.142): the longest run the student has had, how many days they have studied in all, and each milestone with the day they first reached it. Read from the same daily roll as the streak, over all of it, so nothing is stored twice and the record can never disagree with the streak.
- **Where a task result leads**: each `monitoring_results` card (a surfaced result of any task kind, despite the field's name, D18) carries `thread_id` and `message_id` beside its unchanged `result_ref`, both set only where the result is a message the student may open right now — resolved by `chat.service.openable_threads`, in one query for every card, exactly as `GET /v1/notifications` resolves an `agent_task_result` — and both null for a result recorded as text, a research run's id, a message since deleted or a thread no longer readable. `result_ref` is read by one rule for both surfaces (`dashboard.result_message`).
- **The recap's language.** `latest_recap.language` (`en` | `ar`) is the language its `summary` was phrased in: the account's `preferred_language` when the weekly job wrote it (`recaps.language`), which may differ from the interface's when it is read, so a client marks the paragraph's language and direction (WCAG 2.2 SC 3.1.2). Null only for a recap written before migration 0077, whose language was never recorded and is not guessed.
- **Courses on the Dashboard** (founder instruction, 2026-12-22; §32.131). Each is additive to the contract and empty for someone Courses are not for (`catalogue.open_to`, §5.5).
  - **`courses_due`** (basic and full): every course whose filed sets have cards due now, the most due first, each `{course, due}` where `due` is exactly `GET /v1/card-reviews/due?course_id=`'s `total_due` at the same instant (`workspace.cards.due_by_course`, through the same `DueCards` port as `cards_due`). A set filed under no course counts in `cards_due` and in no course, so the courses sum to at most the total. "Up next" names the course of each due review from it.
  - **`upcoming_deadlines[].course`** (full): the course a deadline task is filed under (`scheduled_tasks.course_id`, §32.127), or null; `agent_reads().upcoming_deadlines` now carries the task's `course_id`.
  - A course is named as the catalogue names it, `{id, code, name_en, name_ar}`, both names always set (a course published in one language is named in it for both readers, `Course.name`).

### 17.2 Streak

**Counts consecutive days with at least one substantive study interaction — a message sent and answered, a card review saved, or three pages read in the student's own files. Not app opens, not idle sessions, not opening a deck or a file.** **[DECIDED — `EULEN_UX_BLUEPRINT.md` §9.7; card reviews: founder, 2026-12-22, §32.135; reading: founder, 2026-12-23, §32.142]**

**One rule for a stopped answer, everywhere** (founder, 2026-12-23, §32.142): it counts where any of it was shown, and does not where the student stopped it before a word. `chat.models.was_answered` is that rule and `answered_turn` is it in SQL; the streak, the study days and the recap all count through them.

Implementation: a per-user daily activity roll, one row for each local day that held any of them, with how many turns were answered, how many cards were reviewed and how many pages were read on it. **The student's local day is defined by their profile timezone**, falling back to a request-derived timezone; a day boundary computed in UTC would break a streak for a student studying at 1am local time, which would be a fabricated loss.

**A broken streak is stated plainly if the student looks for it, and never pushed as a loss-aversion notification.** The backend emits no notification on streak break — that is enforced by the notification category enum simply not containing one. **A milestone is told only where the plan has a Dashboard** (§17.4). **[DECIDED — `EULEN_UX_BLUEPRINT.md` §5.8, §9.7]**

### 17.3 Weekly study recap

Plus, Pro and Max. Generated **once a week, at the start of the week, summarizing the seven days prior** — a fixed cadence, not a rolling per-user timer. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §11.4]**

Contents, every item of which must be **something that actually happened**: streak status; which courses/topics real thread activity touched — the catalogue courses the week's conversations were filed under by their catalogue names, in the recap's language (`Facts.courses`, founder instruction 2026-12-22, §32.131), beside the conversations' titles as topics; what the student's agent tasks surfaced — every surfaced task result, whichever kind of task produced it, not recurring monitoring only (founder decision D18, 2026-12-10; `agent.queries.surfaced_instructions`) — Max only, since Plus and Pro have no agent tasks to report on; and notable real milestones.

**If a week had nothing genuinely worth reporting, no recap generates for it.** Silence is the default; a result is the exception. The generator returns `None` and no notification fires — there is no hollow "quiet week!" path in the code. **[DECIDED]**

**Every recap stays available** (`GET /v1/recaps`, latest week first; founder, 2026-12-23, §32.142): the Dashboard carries the latest and the earlier ones are read from here, complete, by any plan that has recaps.

**The full recap is always available to the student first, complete, in the Dashboard — never a teaser requiring a share to unlock.** The share action generates a card version of the *same* content, with nothing added or dressed up that is not already in the recap the student has. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §11.4]** **What it leaves out is the student's conversations** (founder, 2026-12-23, §32.142): the card is drawn on the student's device from the recap's dates and counts only. The summary paragraph, the topics (which are conversation titles), the courses and what tasks found never go on it.

Generation is a scheduled job (§14.2) reading materialised rollups; it makes at most one model call to phrase the recap. **That call has no triggering turn, so it is platform cost** — Group A of the register in §18.9.

### 17.4 Notifications

Rare and factual by default, each category independently toggleable: streak milestone, agent-task results, Council session ready, weekly recap, usage window (approaching or resetting — **disclosed ahead of the block, never after**), billing (always humor-free), and the study reminder a student sets for themselves (founder, 2026-12-23, §32.142). **[DECIDED — `EULEN_UX_BLUEPRINT.md` §9.6]**

**The study reminder** is off until the student chooses a time (`users.study_reminder_time`, `PATCH /v1/me/preferences`), on every plan. It goes at that time on their own clock, at most once a day and never on a day they have already studied, and says how many cards are due where any are. It never mentions the streak or a day missed.

**Streak milestones are not told, or shown, to a student on a plan with no Dashboard** (founder, 2026-12-23, §32.142): they could neither open the streak nor find the switch that turns it off. None is raised on either channel; one kept from an earlier plan is left out of the list, the count and the mark-as-read until a plan with a Dashboard is back. The days still count.

**No notification category exists purely to drive re-engagement.** Every one maps to something genuinely true happening. This is enforced by the category enum being closed and reviewed, not by convention. **[DECIDED]**

Delivery at MVP (web-only) is **in-app via the SSE events stream (§7.5), plus email for categories the student has enabled for email** — in Eulen's one email design, a designed HTML part beside a plain-text part with the same words, in the student's saved language (§22.1, §32.116). `notifications` rows are durable so a student who was offline sees them on return. Native push is a Stage 2/3 concern; the notification model is transport-agnostic so adding push adds a deliverer, not a schema. **[ARCHITECTURE — §32.56]**

**The notification centre reads the durable rows** (§26.2). `GET /v1/notifications` pages a student's in-app rows newest first on the platform's keyset cursor over `(created_at, id)` — a bare array, the next page on `Link: <…>; rel="next"` and `X-Next-Cursor` — with `unread_only` narrowing the same order; `limit` is 1–200 (default 50), the 200 kept from before the list could be paged. `GET /v1/notifications/unread-count` answers `{"count": n}` for the badge. A row recorded only for email (`in_app = false`) is in neither. Marking read is idempotent and never un-reads: `PATCH /v1/notifications/{id}` marks one, and `POST /v1/notifications/read` with `{"through": <id>}` marks that row and every in-app row below it in the list's own order in one statement, answering `{"count": <unread left>, "read_at": <the one instant written to every row it marked, or null where it marked none>}` (a row read earlier keeps its own `read_at`, so a client tells which rows this visit marked, loaded or not, by that instant) — a point rather than "all", so a notification recorded after the newest one the client showed stays unread (one recorded in a transaction that began before that row's and committed after it sorts below it, as it does in the list). A `through` that is not the caller's in-app row is `404`. Each row carries `thread_id`, resolved when read, in one query per page: for an `agent_task_result` whose `result_ref` is a message the caller may open now — still shown (a deleted result is `null` until restored), in a thread they may read under §16.5's rule, an archived thread included because archiving keeps a thread readable by id — it is that message's thread; for everything else it is `null`. The partial index `ix_notifications_user_id_unread` (`read_at IS NULL AND in_app IS TRUE`) serves the count, the unread page and the mark. **[ARCHITECTURE]**

### 17.5 Empty states

Empty Chat, Library, Dashboard and memory panel each have situational copy rather than a bare "no items" message, and the empty Dashboard explains what a task would do with a direct path to create one. These are client concerns; the backend's only obligation is to **distinguish "no data" from "not entitled" from "error"** in every list endpoint, so the client can render the right one of the three. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §9.8; DERIVED]**

---

## 18. Entitlements, Metering & the Credit System

### 18.1 Windows

Limits operate on a **dual rolling-window structure: 5 hours and 5 days.** **[DECIDED — §4.8.1]**

**The capacities are set in credits, and a credit is a fixed amount of cost: 1 credit = $0.001** (§18.3). **[DECIDED — founder, 2026-09-27]**

| Tier | 5-hour window | 5-day window | Web search, 5h / 5d (§18.2) | Absorbed budget per 5 days (§18.9) | Was (peg-era credits) |
|---|---|---|---|---|---|
| Idle | one free session (§32.110) | | | | 123 / 400 until 2026-11-07; 69 / 225 until 2026-11-08; one-time allowance until 2026-11-11 |
| Plus | **124** | **405** | 14 / 48 | 48 | 203 / 660 as Mach until 2026-11-08; 225 / 734 until 2026-11-10; 88 / 289 until 2026-12-15 |
| Pro | **281** | **914** | 28 / 97 | 48 | new on 2026-11-10 (§32.109); 200 / 653 until 2026-12-15 |
| Max | **422** | **1,374** | 54 / 181 | 68.7 | 627 / 2,040 as Escape until 2026-11-08; 710 / 2,308 as Pro until 2026-11-10 |

**The governing bound is a strict ceiling: over any 31 days, one paying student costs at most their plan's ceiling of its lowest monthly revenue — 62% for Plus and Pro, 49% for Max**, everything included: their usage, the card processor's fee, their weekly recaps, and a fixed share of revenue toward shared costs. Each paid plan has its own ceiling setting, so one plan's moves nothing for another. The windows are sized so that emptying them from a full start (7.2 five-day windows in 31 days) stays inside it: Plus 60.07%, Pro 61.53%, Max 48.98% (§32.109). **[DECIDED — founder, 2026-12-15]** Plus's and Pro's general windows grew 1.40×, the measured rise in a turn's mean cost on DeepSeek-V4.1-Flash-1214, and their ceiling rose from 49% to 62% to hold them; Max, Idle, every price and every web-search window are unchanged. Windows cannot be the guarantee, because a failed call touches none of them; the guarantee is the check each provider call passes before it leaves (`CreditService.open_call`, §32.108), which counts real cost, charged and absorbed alike, plus the worst case of everything in flight. `tests/config/test_worst_case.py` and `tests/eulen/accounts/test_cost_ceiling.py` hold it. **[DECIDED — founder, 2026-11-08, §32.107]**

Idle earns no revenue, so it has one free session per account instead: one chat turn, with the files it reads, then the paywall, under a dollar cap of $0.75. **[DECIDED — founder, 2026-11-11, §32.110, replacing §32.107's one-time token allowance]** The 5-day:5-hour ratio is **3.25×** on every paid tier, the 5-hour figure rounded down, deliberately wide enough to absorb a multi-day exam period without granting five independent maximal days. **[DECIDED — `EULEN_UNIT_ECONOMICS.md` §10.3 for the ratio]**

**What this replaced, stated plainly because it reduces paid-tier generosity.** Until 2026-09-27 a credit was pegged to one Low-reasoning message and every other action carried a weight in those units; the windows above in the last column were re-derived on 2026-09-22 against a peg-inclusive cost of $0.00088 per credit. A peg to a message is a peg to a model and a price: every provider price change silently re-denominated every balance, and a window's worst case was a probabilistic estimate over a turn distribution. Measured, the old paid windows let an exhausting student cost more than the tier's own budget. The fixed-dollar credit removes the peg, the weights, the computed safety margin and `CREDIT_COST_USD` together (§18.3), and sizes the windows directly against the bound above. **In real terms Plus's and Pro's windows (the plans then named Mach and Escape; Escape is now Max) are smaller than they were** — that is the decision, not a side effect of it. **[DECIDED — founder, 2026-09-27]**

**Usage limits do not differ between roles.** **[DECIDED — §4.8.2]**

**These values are configuration, read from a single source (`config/base.py`), never scattered as literals.** They are environment-settable so an operator can move one without a release, and the worst-case test is what keeps such a move honest. `economics/run.py` simulates exactly these windows (`DECIDED_CAPACITIES`, asserted equal to the configuration by `tests/economics/test_canonical_capacities_match.py`) rather than deriving them. **[DECIDED — founder, 2026-09-27; DERIVED for the single-source requirement]**

### 18.2 Two pools

**Attachments and text messages share one general credit pool. Web search draws from a separate, distinct quota.** Deep Research and Council draw the general pool, not a dedicated allowance. The UI reflects **two independent budgets, not one combined bar**, so a student who is out of web search but not out of messages is never told they are "out." **[DECIDED — `AIMWARE_CONCEPT.md` §4.8.4; `EULEN_UX_BLUEPRINT.md` §10.2, §10.4; reaffirmed by founder 2026-08-21 with the blueprint named authoritative]**

> **Resolution of record.** An earlier draft of this section collapsed both pools into one, on the reasoning that `economics/` never priced a separate quota. That was the wrong direction of travel: it made this document the sole outlier against four others. **`EULEN_UX_BLUEPRINT.md` is the authoritative basis, and it — together with `AIMWARE_CONCEPT.md` §4.8.4, `USAGE_LIMIT_RESEARCH.md` §3.3, and `docs/evaluations/competitors/PAPERGUIDE_RESEARCH.md` §12 — consistently specifies two pools.** The two agreed buckets are preserved. This document is realigned to them; no other document required a change. **[DECIDED — founder, 2026-08-21]**

**Both pools are now sized and simulated.** The web-search windows in §18.1 keep the number of calls each tier bought when a call was costed at $0.006, rounded down to whole credits, and each request is charged its catalogued vendor price from this pool — Brave at $0.005 a request today. `economics/eulen_economics/buckets.py` models the web-search pool as its own pair of buckets beside the general pool and the overage ledger, and the worst-case bound in §18.1 includes it. **[DECIDED — founder, 2026-09-27; closes §33.2 items 8 and 9]**

The separate quota is enforced by the same token-bucket mechanism as the general pool (§18.4) over the same 5-hour and 5-day windows — a third and fourth bucket keyed to the same user, not a different algorithm.

### 18.3 The credit, and the price catalog

**One credit is one tenth of a US cent of cost — `CREDIT_USD = $0.001` — and every action is charged exactly what it cost.** Not a message, not a token shape, not a peg to whichever model is serving this month. A student's charge for any action is the sum of the catalogued cost of every call it made and every vendor unit it consumed, divided by `CREDIT_USD` (`eulen/accounts/pricing/units.py`). **[DECIDED — founder, 2026-09-27]**

Three consequences follow, and each is a decision rather than an artefact:

1. **Students absorb model-price changes.** When a provider raises a price, the same action costs more credits and a window buys fewer of them; when it falls, more. Eulen's cost of a window is `capacity × $0.001` whatever the model — which is what makes §18.1's bound exact. **[DECIDED — founder, 2026-09-27]**
2. **Purchased credits are valued when they are consumed**, at the price in force then — a purchased credit buys $0.001 of cost, never a number of messages. No balance is converted when a price changes. **[DECIDED — founder, 2026-09-27]**
3. **Auxiliary calls are charged exactly, per call.** The router before a turn, and the memory judge and title after it, are priced like the answer and charged to the turn that caused them (§18.6). The additive `w_aux` coefficient, its initial 0.4, its 1.2 calibration of 2026-09-11 and its 0.8075 measurement of 2026-09-22 are superseded; the history is kept in `OPERATIONS.md` §7 and `eval/economics/REPORT.md`. **[DECIDED — founder, 2026-09-27]**

**Rounding is always in Eulen's favour, and always negligible.** A charge is rounded up to the micro-credit ($10⁻⁹); a grant of purchased credits is rounded down; a hold is a whole number of credits, rounded up, and refunded to the exact charge. Nothing else is rounded.

**The price catalog is the only place a rate lives** (`eulen/accounts/pricing/catalog.toml`). Every model — chat, embedding, transcription — and every metered vendor (Azure Document Intelligence per page, Brave and OpenAlex per request) has an entry keyed by provider, model and service tier, with rates as exact decimal strings.

- **Append-only and effective-dated.** A price change is a new entry with a later `effective_from`; the entry it supersedes stays. A call is priced by the entry in force at the instant it started, so two workers either side of a rolling deploy agree.
- **Versioned by content.** Each entry's `price_version` is a hash of its economic fields, pinned in `catalog.lock`; a changed or removed entry fails the test suite and `python -m eulen.accounts.pricing --check`. Every ledger line records the version it was priced at, so any charge can be recomputed exactly.
- **Priced by the model that served.** A call is priced by `model_served`. A substitute the catalog does not price falls back to the requested model's rate, is logged at `error`, and is flagged on its line (`served_model_priced = false`) — which `tools.reconcile_invoice` reports — so a provider-side substitution is visible rather than silently mispriced.
- **Refused at startup, not guessed at.** A process whose configured chat, embedding, transcription or billed OCR model has no catalogued price refuses to start (`eulen/accounts/pricing/readiness.py`), and readiness reports a price about to lapse.

**The economics simulator reads the same catalog** (`economics/eulen_economics/catalog.py`), so the product and the model of the product price a token with the same number.

### 18.4 The enforcement algorithm

**Two independent token buckets per user, refilling continuously, most-restrictive-wins.** A 5-hour bucket with capacity equal to the 5h limit refilling at `capacity / 5h`, and a 5-day bucket likewise. A request's hold is checked against **both** before admission; admitted only if both have sufficient balance; deducted from both on success. **[DECIDED — `USAGE_LIMIT_RESEARCH.md` §1.4]**

Why token bucket and not the alternatives, restated because it is load-bearing: it is the only algorithm with **zero boundary effect by construction** (which is what "rolling window" actually means), it **natively supports variable-size debits** (which exact, heterogeneous action costs require), it is **O(1) storage per user per window**, and it is the exact mechanism the reference class Eulen models its overage on already uses.

Implementation: a **Redis Lua script** performs refill-check-deduct atomically, so the read-then-write non-atomicity that is the one real objection to token bucket cannot occur. Balances mirror to `credit_buckets` on settle (§4.4).

### 18.5 Reservation before work

Credits are **held before any expensive work begins**, not debited after. A hold is a prediction, sized to decide whether the action may start; settlement charges what it actually cost and refunds the rest. **[DECIDED — founder, 2026-09-27; `eulen/accounts/pricing/holds.py`]**

- **A chat turn holds the 97th percentile of the measured cost of a whole turn** (`HOLD_QUANTILE`, at its conformal rank, §32.109) — its answer and the router before it — for its reasoning level, plus the longest skill instruction its answer could still be given (`TURN_SKILL_TOKENS`), priced at *current* catalog prices from a calibration record that stores tokens, never dollars (`eulen/accounts/pricing/calibration/`, written by `tools.economics_calibration derive`). A price change therefore moves every hold with no re-measurement; a model change needs a new record. **A record carries the `inputs` it was measured under** — the configuration that decides a turn's tokens (`eval/economics/calibration.env`) and a digest of every declared model-visible module — so a change to either is a staleness the suite fails on rather than one nothing can see. A module that changed without changing what it sends — a docstring, a log line, a dependency — is declared with its proof in `eval/economics/holds/reconciled.json` rather than re-measured (§25.2). At today's prices, from the served model's measurement of 2026-12-15 (432 turns at all four levels on DeepSeek-V4.1-Flash-1214, `eval/economics/holds_deepseek/`, §32.109), a turn holds 13 credits at `none`, 27 at `low`, 41 at `high` and 66 at `max`, and a turn keeps back 6, 11, 16 and 41 for its post-turn work. **Retention is held per level [DECIDED — founder, 2026-12-15]**: the work record's refresh runs at the turn's own level (§8.6.1), and a retention pooled across levels held a turn at `none` for what a refresh at `max` writes. A hold moves by up to a credit between runs of the same corpus — 108 real turns per level — and the committed record is the number in force rather than this sentence.
- **A model with no calibration is not refused; it is held at its hard bounds** (`eulen/accounts/pricing/bounds.py`): every call it can make at its estimated input × 1.25 plus its full output cap. Larger, refunded all the same, and correct from the first turn.
- **Deep Research and Council hold predictions**, step by step and all at once respectively (§12.5, §13.5, §32.108): each call's prompt as it is known and the 97th percentile of what calls of its kind have written (`HOLD_QUANTILE`, §32.109). **An upload holds one billed page before its bytes exist**, then tops up to the file's own bound — every page it could OCR and every second it could transcribe — once the file is inspected, and tops up again for its embeddings before they are made (`eulen/knowledge/ingestion/metering.py`). **Library material that did not arrive as an upload** — a pinned passage, an imported reference — holds its chunks' embedding bound (`eulen/workspace/indexing.py`). **An assistant edit in the workspace** — §16.2's drafting and §16.3's card generation — holds its call's prediction under its own action, **`writer_draft`**, which is what gates it: the plan (`entitlements.permits`), the editor's entitlement (`entitlements.writer`, checked by the route) and the student's own window, never `agent_tasks`. That distinction is the whole reason the action exists — `agent_tasks` is Max's alone (§14.1), and a draft is gated by the editor (§16.2 gives Plus, Pro and Max all three sub-editors) rather than by scheduled work. It draws the general pool and carries no post-turn retention. **[DECIDED — founder, 2026-10-13]** When the action was introduced, `EULEN_UX_BLUEPRINT.md` §10.2 gave Idle prose drafting; since the founder's decision of 2026-11-11, Idle's one free session is a chat turn and `writer_draft` is a paid plan's like every action outside `FREE_SESSION_ACTIONS` (§32.110) — Idle keeps the document canvas, and a draft or proposal on Idle is `not_entitled`, which `GET /v1/capabilities` publishes as `writer_drafting` (corrected 2026-12-10).

**An action that costs more than its hold is debited the difference, and a balance may go briefly negative** — repaid by refill, never forgiven and never spendable. This is what lets the hold be a percentile rather than a worst case. **How far negative is bounded**: a student may have at most **3** metered actions in flight, uploads apart (`metering_max_concurrent_actions`), and each can overrun only by its calls' hard bounds. **Uploads have a limit of their own**, **10** files being sent or read at once in chat and the Library together (`metering_max_concurrent_uploads`): as many as one message carries, and neither limit counts the other's work, so a message can be sent while its files are read. A file being read adds nothing to how far a balance goes negative, because what each step of reading it can cost is held before that step is billed. **[DECIDED — founder, 2026-12-25; §32.148]** A hold a dead process stranded stops counting after its 2-hour lease and is released by the `sweep_holds` job, which runs every 5 minutes; the unconsumed work is Eulen's (§18.9). **[DECIDED — founder, 2026-09-27]**

**A hold predicts; a bound limits; neither stands in for the other (§32.108).** A hold decides whether an action may start and is refunded down to what it cost. A call's bound — its prompt's estimate × 1.25 uncached, plus its output cap × 1.07 — is the most it can cost, and is what the 31-day ceiling is checked against as the call leaves. Using a bound as a hold is what once made a Council session hold 1,616 credits for work that costs a small fraction of that.

**The output bound is a request Eulen makes, not a promise the route keeps, and it has been measured to be exceeded once.** Every call carries `max_tokens`, and the cap is what makes the hold and §18.1's worst-case bound numbers rather than estimates (`eulen/accounts/pricing/bounds.py`) — but `eval/thinking/runs/primary.jsonl` holds one `low` turn that reported 17,007 output tokens against the 16,000 sent, with an answer that ends normally, so the model was not cut off by the bound: it went past it. That turn was charged exactly what it reported, and how far the charge exceeded its hold is on the ledger row as `overrun_credits` — §25.3's monitored figure — rather than being absorbed or clamped. **A turn the route does cut off at the bound is charged the same way, exactly what was generated**: its reservation settles rather than releasing, its answer stays in the thread, and it is `truncated` rather than `complete`, with the client told by `output_truncated` on the existing terminal event (`eulen/chat/models.py`, `eulen/accounts/errors.py`). §32.75's exact charge does not have an exception for a turn that ran long; it has an exception for a turn that failed, and this one did not.

A cancelled or failed action is released: the work it actually performed is re-attributed to Eulen (§18.9), and the student is charged nothing. **What that costs across a *retry* — a second provider invocation, still one charge — is stated layer by layer in §24.3.1**, together with the one thing no release can undo: the provider may have been asked twice. **An admission that ends before its caller has the answer is closed at once, holding nothing**, and credits that land for an action already closed are owed back by the transaction that lands them (`eulen/accounts/movements.py`).

### 18.6 Settlement

On completion, the provider's returned `usage` block (§9.3) gives real input, cached-input and output token counts, and each vendor reports its units. **Every call an action causes is written as one `ledger_lines` row** carrying its `reservation_id`, a `step_key` unique within the action (so a retried job never charges twice), the `price_version` it was priced at, its exact `usd` and `credits`, and whose cost it is — `student`, or `platform` with a `cause`. **The action is charged the sum of its student lines, exactly**, and `credit_ledger` records what it held, what it was charged, its real dollar cost and the value of a credit at settlement. **[DECIDED — founder, 2026-09-27]**

**A turn's post-turn work is charged through a retention.** The memory judge and the title run after the answer. A settled turn keeps back the 97th percentile of their measured cost (`HOLD_QUANTILE`; 6, 11, 16 or 41 credits at None, Low, High or Max, from the served model's 2026-12-15 record), charges them exactly as they report, and returns what is left when they finish or after 30 minutes, whichever is first (`auxiliary_retention_seconds`; `sweep_holds` closes a retention whose work never reported). A post-turn call that lands after its retention closed is still written and charged — never dropped — because it is still the student's cost.

**Late lines are routed by the action's state, under its row lock.** A line that arrives while the action is open is added to it; one that arrives after a settle is charged on its own; one that arrives after a release is Eulen's. Settle, release and every late write lock the `credit_ledger` row first, so a line can never land between a settlement's sum and its commit.

**`ledger_lines` is the record; Tinybird is its analytical copy** (§25.2). Every freshly written line is streamed with its provider, model, `price_version`, attribution, cause and units, and a nightly job reconciles the two (§25.2).

### 18.7 Overage

On hitting a limit: **hard block, unless the user has paid overage credits available**, in which case usage continues by drawing against purchased overage. **[DECIDED — §4.8.3]**

Overage is architecturally a **third, non-time-based ledger** — topped up by purchase, never by refill — and the check order is: **5h bucket → 5d bucket → overage ledger.** **[DECIDED — `USAGE_LIMIT_RESEARCH.md` §1.4]**

**Overage markup: 1.4×** `CREDIT_USD` — a purchased credit sells for $0.0014 and buys $0.001 of cost, a fixed 28.57% margin on every one. **[DECIDED — `EULEN_UNIT_ECONOMICS.md` §10.2; re-based on the fixed credit, founder, 2026-09-27]**

**The buyer bears the payment fee, and a reversed payment takes its credits back.** **[DECIDED — founder, 2026-09-27; `eulen/billing/service.py`]**

- **A grant is net of Stripe's fee.** Credits are granted on the checkout's amount times the share that settled to Eulen (the balance transaction's net over its amount), divided by the overage price and rounded down — and only once the charge has settled, so an asynchronous payment is granted on `checkout.session.async_payment_succeeded`, never on the unpaid checkout.
- **A refund takes back its proportional share**, cumulatively: Stripe reports the total refunded so far, so a second partial refund, or the same event delivered twice, moves nothing twice. Rounded up. Credits refunded while a dispute holds them stay taken, however the dispute closes.
- **A dispute holds back its share** when it opens. If it closes in Eulen's favour the credits are returned; if it is lost they are kept and the account's overage purchases are blocked (`purchases_blocked_at`), and overage stops being offered to it. Each dispute of a payment is held and closed on its own.
- **A clawback may take the balance below zero** — credits a reversed payment bought and the student already spent. A negative balance pays for nothing, and the next purchase settles it.
- **Every move goes through the live balance.** The overage balance lives in Redis and Postgres is its mirror (§4.4); a grant or clawback is applied by one atomic script that seeds a cold key from the locked mirror row and writes the answer back to it, so a purchase can neither be erased by the next settle nor resurrect credits already spent.

Overage is **presented plainly at the moment of the block, never pre-sold or pushed proactively.** **[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.5]**

### 18.8 Disclosure before the block

The single sharpest complaint found across the entire competitive research was an undisclosed mid-task cliff. Three obligations follow, all backend-side:

1. **Remaining budget in both windows is queryable at any time** and returned on every generation response, so the composer can surface a lighter signal once a window is more than roughly three-quarters spent. Each pool's budget also carries `near`, the server's own judgement of that line (`usage_near_fraction_remaining`, a quarter left by default), so no client compiles the threshold in (§32.118).
   `message_block` on the same response says whether a chat message sent now would be answered now, and if not why, until when, and whether it is accepted and answered at the reset (§32.132), so a limit is said before anything is written. It is the reservation's own judgement (`CreditService.message_refusal`), read without spending.
2. **Any costly action names its cost before committing** — Deep Research's confirmation is a server-enforced precondition (§12.2), not client courtesy.
3. **A hard block is a distinct, honest response** carrying the window that bound, the reset instant, and whether overage is available — never a generic error. The reset instant is computable exactly, because a token bucket's refill rate is known.

**[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.3, §10.4; `EULEN_COMPETITIVE_LANDSCAPE.md` point 5]**

### 18.9 Platform-borne model cost — the complete register

**The governing attribution rule, per founder decision (2026-08-21):** *any action the model takes that is directly related to executing the model's operation in the course of fulfilling a user's prompt or request belongs to that user's buckets — including operations involving memory, where that memory is drawn from the user's buckets. Such records must never be classified as platform cost.*

Three classification consequences follow:

1. **Every memory-layer operation attributable to a user is billed to that user** — the lifecycle judge, fact embedding on write, and re-embedding after a panel edit alike. Memory is not split between the student and platform cost; it is user-attributed in full.
2. **Marginal per-request retrieval cost is user-attributed**, because it is caused by fulfilling the request. A web-search call is already charged its vendor price against its own pool (§18.2); academic-source calls caused by a turn are attributed to that turn.
3. **Fixed subscription floors remain platform cost**, because they are paid whether or not any student makes a request. The dividing line in Group E below is therefore *marginal versus fixed*, not *external versus internal*.

**Every item below is recorded, not just listed.** A cost Eulen absorbs is written as a `ledger_lines` row attributed to `platform`, and the Group B items carry a `cause` from a closed list — `citation_regeneration`, `structured_retry`, `failed_action` — so the register is a query over the ledger rather than a belief about it. **That includes the cost nobody can measure**: a call abandoned in flight by a timeout or a shutdown is filed at its own request's bound under `failed_action`, flagged `estimated`, so a provider invoice has something to be reconciled *against* rather than a hole where an unknowable call was (§24.3.1). **Group B is bounded per student**: one student can cause Eulen to absorb at most `absorbed_budget_fraction` (5%) of their tier's 5-day general capacity per rolling 5 days, and never less than `absorbed_budget_floor_credits` (48, §32.107) — 48 credits on Plus and Pro, 68.7 on Max. Once it is spent the optional items are skipped and the product degrades honestly (§10.12's uncited answer) rather than absorbing without limit, and §18.1's worst-case bound includes it. **[DECIDED — founder, 2026-09-27]**

What remains here is the genuinely complete list of model-related cost Aimware absorbs rather than passing on. Each row states whether the tier COGS ceilings in `EULEN_UNIT_ECONOMICS.md` §5.1 account for it — the part that matters, because **every group but one sits entirely outside those ceilings and is invisible to the current margin simulation.**

**Group A — model calls with no triggering user turn**

| Item | Where | In the tier COGS ceiling? |
|---|---|---|
| Weekly study recap generation (§17.3) | One call per Plus, Pro or Max user per week, and only in weeks with something real to report | **No** |
| Provider readiness probing (§25.5) | Health checks that touch the inference endpoint | **No** — negligible but real |
| Follow-up questions (§7.11) | One call per chat answer delivered whole, while `FOLLOW_UPS_ENABLED`. It has a triggering turn, and is Eulen's by founder decision (2026-12-14, §32.124) rather than by having none | **No** — unmeasured; about 1,000 to 5,000 input tokens and a few dozen output tokens a call |

**Group B — work a student caused that must not be charged to them**

**A truncated turn is deliberately not a member of this group** **[DECIDED — founder, 2026-10-17; §32.94]**. It is neither a failure Eulen caused nor work the student did not receive: the route stopped at the bound that turn's own dial carries, the answer it did produce was delivered and stored, and §18.5 charges exactly that. So it is the student's cost rather than an absorbed one, and this register stays closed — it is the complete list of what Eulen absorbs, and `AbsorbedCause` is a closed enum (`eulen/accounts/metering.py`) — because what a truncation needs is a record, not an absorption, and it has three: the `truncated` status on the generation row, `output_truncated` on the terminal event, and the warning `TurnRunner._finish` logs with the reported count and the cap when a route goes past one.

| Item | Where | In the tier COGS ceiling? |
|---|---|---|
| Failed or errored generations | §20.5 releases the reservation; the provider may still have billed partial tokens | **Yes** — `failed_action`, inside the absorbed budget and the worst-case bound (§18.1) |
| Citation-enforcement corrective regeneration | §10.12's single retry after a verification failure — Eulen's own error, not the student's request | **Yes** — `citation_regeneration`, inside the absorbed budget |
| Structured-output retries | §9.6's one retry after an answer that did not validate | **Yes** — `structured_retry`, inside the absorbed budget |
| Cancelled-run remainder | §12.3 settles against work performed; the unsettled portion is absorbed | **Yes** — `failed_action` |
| Provider retry after a transient failure | §20.5's circuit-breaker path | **Yes** — `failed_action` |
| Work an interrupted run does again | §12.3, §13.5 — a research run or Council session that resumes repeats the calls it had paid for and not kept; the student pays for each once | **Yes** — `failed_action` |
| A monitoring check that could not read its target | §14.3 — a blocked, removed, restyled or unreachable page the vendor still billed for; the student received no answer | **Yes** — `failed_action`, inside the absorbed budget: a check is not run at all once the budget cannot cover one more |

**Group C — non-conversational model and embedding compute**

| Item | Where | In the tier COGS ceiling? |
|---|---|---|
| **Book-library ingestion — OCR/VLM inference and parsing** | §10.3, per page, across the whole scanned corpus | **No — and this is the largest single item on this list** |
| **Corpus embedding generation** | §10.4, every chunk of the book library | **No** |
| **Re-OCR and re-embedding after an engine or model change** | §33 items 1 and 12; a real, recurring possibility, not hypothetical | **No** |
| Grobid reference extraction | §16.4, per academic PDF | **No** (CPU, not tokens) |
| Cross-encoder reranking with no triggering action | §10.5 — an evaluation run or a background sweep; every rerank a turn or a Deep Research run asks for is charged to that action instead (§32.83) | **No** — recorded with the `reranking` compute purpose from the provider's receipt; the provider's spend fuse applies before a call or retry. Missing usage is unverified, never a measured zero. |

**Memory operations are deliberately absent from Group C.** Under the attribution rule above they belong to the user's buckets in full — lifecycle judgements, embedding on write, and re-embedding after a panel edit — and are charged exactly, through the turn's retention (turn-triggered) or directly (panel-initiated). They are recorded here only to make their absence legible rather than look like an oversight.

**Group D — development, evaluation and calibration spend**

**Every activity in this group is tracked separately** (founder, 2026-08-27), through the
`activity` dimension of §32.72 rather than through `purpose`. The `activity` column below
is that value.

| Item | `activity` | Where | In the tier COGS ceiling? |
|---|---|---|---|
| Retrieval evaluation harness, LLM-judge tier | `retrieval_eval_tier2` | §10.13, nightly and per release candidate | **No — recurring** |
| Arabic OCR/parsing bake-off | `ocr_bakeoff` | §33.1 item 1 | **No — one-off** |
| 256K latency/throughput load test | `load_test` | §33.1 item 3 | **No — one-off** |
| Prefix-cache measurement | `prefix_cache_measurement` | §33.1 item 4 | **No — one-off** |
| Paper-rung comparison — Exa and Firecrawl against the free academic stack | `paper_retrieval_comparison` | §33.1 item 6 | **No — one-off** |
| Web-search provider bilingual evaluation | `web_search_evaluation` | §33.1 item 7 | **No — one-off** |
| `dspy` offline prompt compilation | `dspy_compilation` | §9.7 | **No — periodic** |
| Pixel-space retrieval experiment | `pixel_retrieval_experiment` | §33.1 item 5 | **No — one-off** |
| Reasoning-effort evaluation — the judge panel | `reasoning_effort_evaluation` | `eval/thinking/` (founder, 2026-09-25) | **No — one-off** |

**Group E — structurally unbilled populations**

| Item | Where | In the tier COGS ceiling? |
|---|---|---|
| **The entire Idle tier** | A deliberate cost centre at a flat $1.00/user/month ceiling — not a margin target | **It *is* the ceiling.** At scale this is the largest recurring platform-borne cost in the product: at the Base scenario's mature 120,002 active users, an all-Idle population would run $120K/month at ceiling |

**Group F — fixed third-party floors, paid whether or not anyone makes a request**

Only the *fixed* component belongs here. Per-request cost against these same vendors is user-attributed under the rule above, and is not platform cost.

| Item | Fixed component (platform) | Marginal component (user's buckets) |
|---|---|---|
| ~~**Elicit**~~ | ~~The monthly seat, paid regardless of call volume~~ — the row is dead as of the 2026-09-18 removal (§33.2 item 1); nothing is paid for a seat nobody is buying | ~~Per-call cost, amortized into the Deep Research weight~~ — the weight is gone; Deep Research is charged its exact calls (§12.5) |
| **Firecrawl** | The plan fee; its included credits do not roll over | Credits a scrape consumed — one a page, one per PDF page parsed — caused by a turn or a monitoring task, at the extra-credit price of the plan the account is verifiably on (§18.11) |
| **Web-search API** | Brave's $5 monthly credit; Tavily has no fee | Per-search cost — a Brave request or a Tavily credit, at its catalogued price against the web-search quota (§18.2) |
| **Hosted browser** | The plan fee and its included hours | Session minutes — rung 3 of the fetch ladder (§18.11) |
| **OpenAlex** | $1/day free allowance per key | $1 per 1,000 searches beyond it (§10.7.2), caused by turns; a self-hosted snapshot converts this into Group C |
| **Tinybird** | Ingestion for the cost ledger itself — §25.2, measuring cost costs money | — |

**Two things worth stating plainly about this register.**

First, **the tier COGS ceilings cover Group E and the per-turn portion of nothing else.** Groups A–D and F's fixed components are above-the-line costs the margin simulation never counted, so the simulated 75–90% margins are gross margins on conversational inference, not company margins. That is not an error in the economics package — it was scoped to per-user conversational cost — but reading its output as total cost would be.

Second, **most of these are currently unmeasured.** §25.2's ledger is what converts this list from an inventory into a number, and every item above is tagged so it can be summed independently. **Groups A, B, C, E and F are tagged by `purpose`** (§9.4), which classifies request-path calls. **Group D is tagged by `activity`** (§32.72) — a second, independent dimension on the same stream, because a development experiment is not a kind of request-path call and `purpose` is closed. Both dimensions are on every row, so product cost and development cost are one `GROUP BY` apart rather than two systems.

Third, and until recently the sharpest hole in the register: **several of these items are not billed in tokens, and the ledger could not represent them at all.** Group C's book-library OCR is billed per page and Group F's marginal components per request, so every one of them summed to zero — a zero that meant "the ledger has no shape for this" and read as "this cost nothing", against the item this very table calls the largest single line. §25.2's rows now carry a `cost_kind`, and a `vendor_call` records the vendor, its billing unit and the unit count alongside the dollars. The per-page and per-request lines below are therefore measurable the same way the token ones are, and a vendor with no catalogued price is reported as *unpriced units* rather than as free — and is never called on a student's behalf (§18.3).

**Two consequences of the attribution rule, surfaced rather than buried.**

A recurring-monitoring run (§14.3) that **completed** — read its page — is **billed to the student even when it found nothing worth surfacing**, because that check is the standing instruction they set up, carried out; it costs exactly the scrape, since no model call is made for a check that found nothing. A student can therefore spend credits on silence, and is told what a check costs before creating the task and what each run cost after it (§14.3). A run that **could not read its target** is not billed: the student received no answer, so it is Group B below — `failed_action`, Eulen's, bounded by the absorbed budget. **[DECIDED — 2026-09-29; closes §33.2 item 7; §32.78]**

**Group B is my reading of the rule's boundary, not something the rule states.** Failed generations, citation-enforcement regenerations, structured-output retries and provider retries all occur "in the course of fulfilling a user's request" by the letter — but none of them *fulfils* it, and charging a student for Eulen's own failure would charge them for something they did not receive. **They are therefore platform cost**, recorded with a `cause` and bounded per student by the absorbed budget above. If the intended reading is stricter — that any token spent on the request path is the user's regardless of outcome — this is the one group that moves, and it is a one-line change to the settle path.

### 18.10 Priority

Queue priority by tier — Standard (Idle), Priority (Plus and Pro), Highest (Max), with Max additionally receiving prioritized compute. This is an admission-control property, specified in §20.2. **[DECIDED — §4.9.2]**

### 18.11 Every paid dependency, and what bounds it

§18.9 says *whose* each cost is. This section says, for every paid or quota-bound thing Eulen touches, **how it bills, who bears it, and what stops it running away** — because a cost attributed correctly but unbounded is still a margin risk. Prices and billing terms are recorded with their sources in `eval/launch/price_catalog_evidence.json`, retrieved 2026-09-27. **[DECIDED — 2026-09-27]**

**Usage-billed, per call — metered exactly, line by line (§18.6).**

| Dependency | Bills | Price in the catalog | Borne by | Bounded in Eulen by | Bounded at the vendor by |
|---|---|---|---|---|---|
| **DeepSeek** — chat | tokens | per model, effective-dated (peak rates) | the student whose action caused it; Eulen for §18.9 A–D | holds and windows (§18.1, §18.5); 3 actions in flight, uploads apart; absorbed budget; admission at 400 concurrent (§20.2); spend fuse ($150 a day) | account concurrency of 2,500; the prepaid balance |
| **Model gateway (OpenRouter)** — embeddings, transcription, page embeddings, reranking | tokens; audio seconds | per model, effective-dated | as above | as above; spend fuse ($25 a day) | the account's own spending bound |
| **Azure Document Intelligence** — OCR | pages (`prebuilt-layout`) | $10 per 1,000 | the uploader; Eulen for the book library | the upload's page bound held before OCR (§18.5); per-file caps; spend fuse, which also stops the book-library run | the resource's own quota |
| **Firecrawl** — fetch rung 2, §14.3 monitoring | credits: 1 a page, +1 per PDF page, none for a fetch that returned nothing | $5.00 per 1,000 until 2026-10-08, then $2.50 — the Standard plan's extra-credit rate, the account being on Standard (below) | the student for a check that completed; Eulen for one that could not read its page (§18.9 Group B) | each scrape held at its bound before it runs, PDF parsing capped at `FIRECRAWL_PDF_MAX_PAGES` (4) and reached only for a PDF with no usable text layer (§32.82); pacing, which holds every Firecrawl call to the Free plan's 10 requests a minute, two concurrent browsers and 1,000 credits a month whatever the plan; spend fuse | the plan's credits and concurrency; HTTP 402 when auto-recharge is off |
| **Firecrawl** — research index (§10.9 paper rung) | nothing: measured at zero credits across 500 calls | not charged | — | pacing | — |
| **Brave** — web search | requests | $5 per 1,000 | the student, from the web-search pool | the discovery call held first; the web-search windows; pacing at 5/s; spend fuse | 50 queries a second |
| **Tavily** — web search, the secondary provider | credits: basic search 1 | $8 per 1,000 | the student | as Brave; the request names `search_depth="basic"` rather than trusting a default | 1,000 requests a minute in production |
| **OpenAlex** — academic search | searches; lookups free | $1 per 1,000 | the student | pacing, including a 900-call daily allowance; spend fuse | $1 a day free |
| **Hosted browser** — fetch rung 3 | session minutes, rounded up, one-minute minimum | $2 per 1,000 minutes ($0.12/hour, Developer overage) | the student | each session held at its bound; spend fuse | concurrency only — **the vendor has no caps and no cut-offs**, and a session left open bills for up to six hours |

**Usage-billed, shared — platform overhead, bounded but not attributed.** These scale with use but no single request's share of them can be stated, so they are not charged to students; they are bounded instead.

| Dependency | Bills | Borne by | Bounded by |
|---|---|---|---|
| **Redis (Railway service)** | resources used: RAM $10 per GB-month, CPU $20 per vCPU-month, a volume $0.15 per GB-month; private-network traffic is not metered | Eulen | the per-principal rate limit (§6.4); `maxmemory` with `noeviction`. **Upstash was dropped on 2026-10-06**: a streamed answer is about two commands per token, about $0.021 a turn against $0.0011 of inference on pay-as-you-go, with a hard 10,000 commands a second (`OPERATIONS.md` §7, *Redis: Railway's own instance*) |
| **Cloudflare R2** | storage $0.015/GB-month; writes $4.50 and reads $0.36 per million; free egress | Eulen, for as long as a file is kept (§4.6) | the per-account storage allowance (`STORAGE_ALLOWANCE_BYTES`, 5 GB across chat attachments and Library uploads, the same on every tier, with no upgrade wording — **[DECIDED — founder, 2026-09-28]**; a file removed from the Library is kept and paid for but no longer counted — **[DECIDED — founder, 2026-12-25, §32.148]**); the presigned `PUT` signs the declared length, so the size checked is the size stored; a file that is not the one declared is deleted unread, and one that could not be read is not counted |
| **Railway** | compute and egress per second | Eulen | fixed process counts and the admission semaphore |
| **Supabase Auth (self-hosted)** | the Railway compute, database and volume it runs on; no vendor plan | Eulen | signup abuse controls (§6); the per-principal rate limit (§6.4); GoTrue's own limits are raised so that a campus behind one address is not throttled (`OPERATIONS.md` §7) |
| **Tinybird** | compute seconds and storage | Eulen | appends batched per settlement; ingestion never gates the work |
| **Sentry** | events beyond the plan's quota | Eulen | spike protection and a spend cap (`OPERATIONS.md` §7) |
| **Resend** | emails beyond the plan | Eulen | one email per notification a student opted into, only to their own verified address, and every notification follows an action their windows already bound (§17.4); one per account email the identity provider asks for (§32.115), at most one a second per address (`GOTRUE_SMTP_MAX_FREQUENCY`), behind Turnstile on sign-up and recovery (§6.1) |

**Transaction-billed — Stripe.** 2.9% + $0.30 a card payment, +1.5% international, +1% currency conversion. **An overage buyer bears the processing fee**: credits are granted on what settled (§18.7). **Eulen bears what a buyer cannot be charged**: the fee on a refunded payment, which Stripe does not return, and $15 for every dispute received, which Stripe never returns, plus a further $15 each time Eulen counters one, returned only if it wins (US schedule; `docs.stripe.com/disputes/how-disputes-work`, read 2026-10-06). A lost dispute ends that account's overage purchases, which bounds how often either can recur.

**Free, and kept free.** Crossref, arXiv, DOAJ, PubMed, Springer's free tier, Turnstile, the self-hosted Grobid and the disposable-domain list cost nothing per call. Each still has a pacing row (§32.73), because a free API's limits are enforced by revocation.

**Six layers stop a cost running away, each for a failure the others cannot see.**

1. **The student's windows** bound everything a student causes, exactly — a paid plan's worst month stays inside its cost ceiling (§18.1).
2. **Holds taken step by step** decide whether each step of an action may start: a turn or a research round as predicted, and a billed read or render at its exact price or bound, just before it runs. A step the window cannot hold is never taken, and the action degrades rather than overruns (§18.5).
3. **The absorbed budget** bounds what one student's failures can cost Eulen (§18.9).
4. **Pacing** holds every vendor to its published rate and daily allowance, before a vendor has to (§32.73).
5. **The spend fuse** is a daily dollar ceiling per billing account across every student and every platform job (`SPEND_CEILINGS_USD`, `eulen.accounts.fuse`). It is fed by every priced line and asked before every billed call — the pacer, the fetch ladder, uploads, the book-library run and the metered inference path — so it bounds what no window pays for: loops, defects, platform jobs, evaluation left running, more students at once than a contract was bought for. It warns at half, alerts at four-fifths, and at the ceiling closes the account until the UTC day turns; a closed account degrades exactly as an absent one does (§32.44). It fails open without a broker, like the pacing gate beside it, because the next layer holds.
6. **Vendor-side limits** — DeepSeek's prepaid balance, the gateway's spending bound, Firecrawl's auto-recharge cap, a Browserbase project session timeout, Sentry's spike protection — are the backstop that holds even when Eulen's own process does not. Which to set, and to what, is `OPERATIONS.md` §7's checklist.

**And the ledger is checked against the invoices**, so spend that escaped all of the above is found rather than assumed away: nightly against Tinybird, monthly against every provider's and vendor's invoice (`tools.reconcile_invoice --invoice … --vendor …`, §25.2). Two gaps are known and are closed only by that check: a Firecrawl scrape a client-side timeout abandoned but the vendor completed, and a hosted-browser session a crashed process left open. Both are bounded — the first by one scrape's credits, the second by the session timeout set at the vendor.

**Free allowances are not netted per call.** OpenAlex's free dollar a day and Brave's free five dollars a month are account-level, so a student is charged the catalogued price and the allowance is Eulen's; the invoice reconciliation shows the difference. Firecrawl's included plan credits are the same kind of thing — the plan fee, paid whatever is used — so a credit is catalogued at its *marginal* price: what one more credit costs once the allotment is spent.

**Firecrawl's price follows the plan, so the catalog follows the verified plan.** Extra credits are bought in 5 USD increments, and what an increment buys depends on the plan: 1,000 credits on Hobby, 2,000 on Standard, 2,500 on Growth, 5,000 on Scale — $5.00, $2.50, $2.00 and $1.00 per 1,000. The plan's "overage allowance" is headroom while a top-up settles, not a cheaper tier, and the Free plan cannot buy credits at all: past its allotment every scrape answers `402`. **Rule: a credit is priced at the extra-credit rate of the plan the account is verifiably on; until that is verified, at the highest such rate of any self-serve plan — Hobby's $5.00 per 1,000.** That price never understates what a credit costs, whichever self-serve plan the account turns out to be on; `tools.firecrawl_plan` reads the account's plan through Firecrawl's own usage endpoint, and a new effective-dated entry at the verified plan's rate stops the overcharge from the day the account moved onto it. **The plan is established as of 2026-10-06 — Standard, 100,000 credits a month, 25 concurrent browsers, $5 per 2,000 extra credits (founder) — so the catalog carries an entry at $2.50 per 1,000 from 2026-10-08.** Eulen nevertheless holds every Firecrawl call to the **Free** plan's limits (10 requests a minute, two concurrent browsers, 1,000 credits a UTC month), as a conservative ceiling that a lapsed or downgraded plan cannot surprise. **[DECIDED — 2026-09-28, plan and ceiling 2026-10-06; source and arithmetic in `eval/launch/price_catalog_evidence.json`]**

**What that price costs a search.** A hosted read is held at one scrape's bound — five Firecrawl credits, the page and four PDF pages (`firecrawl_pdf_max_pages`) — before it is made: at the Standard plan's $2.50 per 1,000, $0.0125, held as 13 of a student's credits (a hold rounds up to a whole credit, `hold_credits`) and refunded down to what the scrape actually used. A search itself holds its discovery call, one Brave request: 5 credits. So a Plus 5-hour web-search window (14) holds a search but not a search and a hosted read at once, Pro's (28) a search and one, Max's (54) a search and three, and Idle's (300) a search and twenty-two. Hobby's $5.00 per 1,000 held twice as much per read until the plan was verified on 2026-10-08.

---

## 19. Billing

### 19.1 Processor

**Stripe is the sole payment processor. No MENA/regional-specific payment rails are required.** **[DECIDED — §4.9.4]**

### 19.2 Subscriptions

Four plans: **Idle (free, one session), Plus ($9/month or $89/year), Pro ($19/month or $179/year), Max ($39/month or $359/year)**. **[DECIDED — founder, 2026-11-08, §32.107 and §32.109, superseding §4.9.1's names and prices]** **Annual billing is offered at launch alongside monthly**, with the toggle defaulting to annual and monthly demoted to secondary. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.1]**

Stripe integration follows the same discipline Track A applies to its own Stripe feed, for the same reasons:

- Webhook receipt is **verified with `stripe.Webhook.construct_event`**, then the **raw verified envelope is persisted synchronously — one indexed insert — before acknowledging with 200**, then processing is dispatched to a worker. Assigning all storage to the worker would lose an event outright if Redis were unavailable at the moment of receipt, and would remove the unique constraint that makes duplicate delivery safe.
- **Idempotency is keyed on the Stripe event id** with upsert semantics; at-least-once delivery is assumed.
- **Unknown event types are stored and acknowledged, never rejected** — refusing an unrecognised type converts a delivery into an infinite retry.
- **An event may be processed before the one it depends on.** One about a subscription, a purchase or a dispute not yet on file changes nothing then, and is applied again as soon as its subject is recorded (`EventProcessor._apply_again`).

**[DERIVED from `AIMWARE_BACKEND_ARCHITECTURE.md` §8.1–§8.3, §14.5, applied to Eulen's own receiver]**

**Stripe is the sole source of truth for money.** Eulen's own tables record entitlement state, never a parallel revenue figure, and the Track A event vocabulary deliberately carries no revenue type (§23.2).

### 19.3 Tier presentation

The four plans (Idle, Plus, Pro, Max) shown together with Plus visually central, an honest daily-equivalent figure beneath the sticker price, and annual defaulted. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.1]** The backend's part is exposing prices, intervals and the daily-equivalent as computed values rather than hardcoded client strings, so a price change never requires a client release. Each plan also carries its monthly equivalent — a yearly price over twelve months, a monthly price as itself — so "about $X a month" is the server's figure too; both equivalents round half-up to the cent, so neither claims the plan costs less than it does, and both are unit conversions, never discounts (§32.146). They are served twice from one builder: to a signed-in student inside `GET /v1/capabilities`, and to anyone — the marketing site's pricing page — by the public `GET /v1/plans` (§32.126).

### 19.4 Upgrade triggers

**Right after a real win — or at a limit hit mid-genuine-use — never at signup, never on a fixed timer.** The limit-exhaustion moment already *is* the trigger; no separate manufactured prompt exists, and the backend exposes no "should we prompt an upgrade" endpoint that could become one. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.7]**

### 19.5 Downgrade and payment failure

**Paused, resumable on re-upgrade — nothing is lost.** Scheduled agent tasks, in-flight deep research, and Council/study-group access all go **dormant** rather than being deleted or becoming permanently inaccessible when a student drops to Idle or a payment fails. Re-upgrading picks everything back up exactly where it was. **The product deliberately does not distinguish a lapsed card from an intentional downgrade**, because the same graceful pause serves both. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §10.8]**

Implementation: `subscriptions.status = 'paused'` plus an `entitlement_snapshots` row. **Dormancy is computed from current entitlement at use time, never materialised as a destructive write** — no job deletes or rewrites a student's tasks or skills on downgrade, because a resume must be exact. **[DERIVED + ARCHITECTURE — §32.58]**

### 19.6 Institutional licensing

In MVP scope, a fourth commercial track alongside the three tiers, with founder-decided mechanics: **[DECIDED — §4.9.3]**

| Mechanic | Rule |
|---|---|
| **Sign-up** | **Sales-assisted only.** No self-serve institutional purchase flow, and therefore **no institutional checkout endpoint exists in this backend** |
| **Seat provisioning** | **Unique single-use activation keys.** A student redeems a key during account creation; possessing a valid key *is* the proof of eligibility — no separate university-email verification |
| **Seat entitlement** | A full **annual Plus, Pro or Max subscription** — one tier per institution, not a mix. Not a separate institutional-only tier: every entitlement in §18 applies exactly as it does to any other student on that tier |
| **Pricing** | Annual sticker price × seat count, with a volume discount: **10% (10–49), 20% (50–199), 30% (200–499), up to 35–40% negotiable (500+)** |
| **Billing** | One lump invoice covering the seat pool |
| **Overage** | An institutional student who wants usage beyond the seat pays **individually, via their own card**, exactly like any other subscriber |
| **Payment failure** | If the institution's renewal lapses, the system **first attempts the affected student's own personal card if one is on file**; if none exists, the seat follows the ordinary expiration/downgrade handling of §19.5 |
| **Access loss** | Graduation, transfer and non-renewal all resolve through the **standard subscription-expiration flow** — there is no bespoke institutional revocation mechanism |
| **Admin visibility** | **One designated admin account per institution**, with a dashboard showing seats used, who holds each seat, and usage statistics. **No multi-admin and no role-based permission system at MVP** |

Two backend consequences worth stating explicitly:

1. **A student on an institutional seat must still be able to add a personal payment method**, purely as a standing fallback, even while fully covered by the institution. The billing settings surface is therefore identical for institutional and individual students. **[DECIDED — §4.9.3; `EULEN_UX_BLUEPRINT.md` §5.9]**
2. **Activation keys are stored hashed**, are single-use with an atomic redeem, and rate-limited per IP — a guessable or replayable key is a free subscription.

The discount schedule is **set by market/positioning judgment, not by cost**: the simulation shows Plus clearing a 50%-true-margin floor up to a 90% discount and Max at every level tested (run for the plans then named Mach and Escape, at their prices). Since §32.107 no seat sells past what its plan's cost ceiling leaves room for, about 10% off, because a seat keeps its plan's windows whatever it sold for. The schedule's origin is recorded so it is never later defended as derived from cost — and so it is re-checked if the underlying cost basis ever changes, since institutional seats are annual and a mid-contract change lands inside a committed term. **[EVIDENCE — `EULEN_UNIT_ECONOMICS.md` §11.3]**

**How the lapse mechanism runs (§32.101).** Every seat carries its own `paid_through`, stated from the contract's term at provisioning and moved only forward by a renewal, and **a redeemed seat stops at that date** — not when anyone acts. An operator lapses or renews an institution through the signed administrative surface, never the institution's own admin and never Eulen on its own, because institutional money may arrive by invoice, transfer or cash: a lapse stops new redemptions at once, and a renewal extends every seat, returns the institution to `active` and resumes the holders whose seat's end had paused them. Seven days before a seat ends its holder is told which of two things will happen; at the date the seat sweep either starts the payment-failure row's fallback — the seat's tier, monthly, on the student's own card, **only on their explicit versioned consent and at the price it named**, with one off-session attempt that pauses at once on a decline or an authentication request — or applies §19.5's pause. **The fallback ships switched off** (`INSTITUTIONAL_CARD_FALLBACK_ENABLED`) until a Stripe test-mode run proves it; while off, every seat that ends pauses. Stripe's reports on the institution's own invoice are attributed to the institution and recorded beside the operator's actions, and never reach a student's plan. A personal plan in force is never paused, resumed or re-dated by a seat; a seat held behind one takes over when it ends. The access-loss row still holds for what a student experiences — the seat's term ends and the standard pause applies; the operator's lapse is the one institutional control, by the founder's decision of 2026-10-22 (§32.100).

**The admin account and what its dashboard shows** (frontend-driven enhancements, 2026-12-10; migration 0079). The one designated admin is still one column, `institutions.admin_user_id`, with no roles and no list; what changed is how it is set and what it sees.

- **Designated by an operator, at any time.** `PUT /internal/v1/admin/institutions/{id}/admin` names the account by the address it signs in with — matched case-insensitively against live accounts, `404` when none uses it, `409` when two do — and makes it the admin, replacing any other: provisioning can name the admin only if the account already exists, and the person who runs the page usually signs up after the deal closes. A provisioning that does name the admin is the institution's first designation, so its `provisioned` row names that account in `admin_user_id` and no previous admin. It takes the same signature, operator and evidence as a lapse, records an `admin_designated` row in `institution_events` naming the account it made the admin and the one it replaced (`admin_user_id`, `previous_admin_user_id`; migration 0085, the founders' decision of 2026-12-12 — designations recorded before it were not backfilled, because the replaced account was never recorded and would have to be invented, so theirs are null), and changes and records nothing for the account that is already the admin. **One account administers at most one institution**: a designation or a provisioning naming an account that already administers another is refused, under a lock on the account's row so two at once cannot both succeed. The operator's view carries `admin_email`, and each history row its `admin_user_id`, `previous_admin_user_id` and their current addresses (`admin_email`, `previous_admin_email`); beside every address, whether that account is deleted (`admin_deleted`, `previous_admin_deleted`, null where no account is named), because a soft-deleted account keeps its address (§4.6) and would otherwise read as live.
- **An institution's history stays readable after a rollback past a new kind** (the founders' decision of 2026-12-12). `institution_event_kind` is a native enum, and Postgres cannot drop a value from one, so a later release's new kind outlives a rollback of the code. `institution_events.kind` is therefore read through `eulen.data.base.read_tolerant_enum`: a stored kind this release does not know reads as an `UnknownEnumValue` rather than raising, and the operator's view shows the row in its place, as `kind: "unknown"` with the stored label in `unknown_kind` beside its operator and evidence — never failed on and never dropped. Writes still accept only a kind this release knows. **This protects rollbacks to this release and later ones only**: a release built before it (0079's through 0084's) still fails on an unknown kind, which is why 0083 chose a table of its own; nothing was deployed when it shipped. `tests/eulen/billing/test_institution_history_rollback.py` adds a genuinely unknown value to Postgres and reads it through the ORM and the signed route. **[DECIDED — founders, 2026-12-12]**
  - **Every other native enum column is tolerant or strict by what reads it** (the founders' decision of 2026-12-14). A history, audit or display column — one nothing branches on — is read through `read_tolerant_enum` too: the rest of `institution_events` (`from_status`, `to_status`), `study_group_events`, `entitlement_snapshots`, `picture_moderations.action`, `ledger_lines`, `retrieval_events`, `generations.purpose` and `.failure_cause`, `card_set_attempts.scope` and `study_group_reports.resolution`. A response that shows one carries `unknown` with the stored label in an `unknown_…` field (`eulen.data.base.shown`, `unknown_label`), and the account export carries the label as stored. A column a business rule branches on — plan, seat, ledger, movement, job and ingest state, roles, kinds, languages, and `notifications.category`, `profile_pictures.source` and `document_revisions.origin`, whose readers decide from them — stays `native_enum` and **fails closed**: an `UnknownEnumValue` would make every `is` / `in` test on it quietly false, which mypy cannot force a reader to face, so a rollback past a new value there fails the reads that meet it (an account export closes as `failed` with `LookupError`) rather than taking a wrong branch. `tests/eulen/data/test_enum_tolerance.py` requires every native enum column in the metadata to be tolerant or on its `STRICT` list with a reason; `tests/eulen/data/test_enum_rollback.py` reads genuinely unknown values through the ORM, the operator's views and the export, and shows the export failing closed on a strict one. No migration: the types are unchanged. As above, this protects rollbacks to this release and later ones only. OPERATIONS §8 lists both sets. **[DECIDED — founders, 2026-12-14]**
- **An operator adds seats and replaces lost keys** (§32.145; migration 0104). `PUT /internal/v1/admin/institutions/{id}/seats` grows the pool to the total it states and returns the new seats' keys once: they end on the same date as the rest, and are sold at an agreed discount or the band for the new total, inside provisioning's bounds. `POST …/{id}/keys` gives seats nobody has redeemed new keys, once, and the old ones stop working in the same write — all of them, or only those one provisioning or addition minted (`event_id`). Both take an operator and evidence and are recorded (`seats_added`, `keys_replaced`, with how many in `seats` and what they were sold at in `discount`; a provisioning records both too). A redeemed seat stays its student's until the term ends: nothing takes one back or passes it on.
- **`GET /v1/me` says whether the account is an admin** (`institution_admin`), so a client offers the institution page only to the account it is for and never probes the admin routes to find out. It discloses nothing new: the caller learns a fact about their own account.
- **The seat view states the standing and the term**: `status` (`active` | `lapsed`, as only an operator sets it) and `paid_through`, the latest seat's term end — the date a renewal extends, the operator view's same value.
- **A holder who deletes their account is shown to the admin no longer** (§4.6). The seat stays `redeemed` and counted, with a null `holder_email`; the usage view, its totals and the file have no row for it.
- **The usage view reports only what the seat paid for** (the founders' decision of 2026-12-12). An action counts toward a seat when it settled, was not paid from purchased credits (`from_overage`), and at its admission instant — the ledger row's `created_at`, when the plan in force decided it could run and its budget was reserved — all three held: **the account was on that seat** (at or after its `redeemed_at`, and no later redemption by the same account — the seat an account is on comes from the order it redeemed them in, because a same-tier second redemption moves it without writing a snapshot); **the seat was the payer** (the account's latest `entitlement_snapshots` row at or before that instant, ties by `created_at` then `id`, has `to_status = 'institutional'`); and **the institution's term in force had not ended** (the instant is before the `paid_through` of the institution's latest `provisioned` or `renewed` event at or before it — every seat shares that date and only those two write it; an institution provisioned before migration 0050 has no `provisioned` event, and its first term is the year 0050 gave its seats from the institution's creation). So use before redemption, on a plan of the student's own bought while on the seat, on the personal-card fallback — including across a gap a later renewal extended the seats over — while paused, between a term's end and a renewal the seat sweep had not yet reached, and on another institution's seat is the student's own, and reporting it would disclose a student's own use to a third party. Excluding overage is the privacy-minimising reading of "usage statistics" above, reversible by the founders. Computed as one grouped query by intersecting, per seat, the attachment, the account's `institutional` spans and the institution's terms, and joining the ledger on each span (`ix_credit_ledger_user_id_created_at`); a seat's spans are disjoint, so nothing is counted twice. Each row carries its `seat_id`, a holder with nothing that qualifies is a row at zero, and `total_actions` and `total_credits_spent` are summed by the server.
- **The student list downloads as a file, and every download is audited** (migration 0083). `GET /v1/institution/usage/export` answers exactly the usage view's rows and figures, in its order (email, then seat), as `text/csv; charset=utf-8` — UTF-8 with a byte-order mark, RFC 4180 (CRLF, minimal quoting), `Content-Disposition: attachment; filename="eulen-students-YYYY-MM-DD.csv"` (the UTC day of the export) and `Cache-Control: no-store`. A header row in the admin's saved language (`Email`, `Activated (UTC)`, `Actions`, `Credits used`; the institution page's own column names), then one row per seat in use: the address, the UTC date of `redeemed_at`, actions as an integer and credits used as a plain decimal, in ASCII digits whatever the language. No seat ids, keys, unused seats or totals row. A cell that would start a formula (`=`, `+`, `-`, `@`, tab, carriage return) is written with a leading `'`. Refused exactly as the seat and usage views are, then limited per admin (`institution_export_rate_limit_per_hour`, 30). Each file writes one append-only `institution_exports` row — the institution, the admin account (`ON DELETE SET NULL`, so it never blocks removing an account), the row count and the instant — in the transaction that read the rows, so a refusal writes none. Its own table rather than an `institution_events` kind, because a new enum value is one the previous release could not read back after a rollback. §25.4's archive carries an account's exports as its own record.

---

## 20. Saturation, Queueing & Priority

### 20.1 The commitment

**Load beyond available inference capacity is absorbed by a queueing mechanism, never a hard failure.** **[DECIDED — §4.14]**

### 20.2 Admission control

Every inference request passes through an admission-control layer holding a **bounded concurrency semaphore** sized to the provider's confirmed capacity, fronted by a **priority queue with three classes**:

| Class | Tier |
|---|---|
| Highest | Max (prioritized compute) |
| Priority | Plus and Pro |
| Standard | Idle |

**[DECIDED — §4.9.2 tier matrix]**

Priority affects **queue position only**, never capability, never reasoning quality, and never tool availability — coupling priority to capability would violate §9.5's decoupling requirement by a different route.

Starvation is prevented by aging: a Standard-class request's effective priority rises with wait time, so a busy paid cohort can never indefinitely block a free-tier student. Without aging, "priority queue" degrades into "Idle does not work during exam week," which is a different product than the one that was decided. **[ARCHITECTURE — §32.59]**

### 20.3 The queued state

A queued turn emits a **genuine `queued` event on its SSE stream**, distinct from ordinary latency and distinct from a usage-limit block. **Per the founder's decision: no estimate, ever** — a visible status, never a number and never a countdown. This is never wrong because it never claims anything specific, which is the correct posture for a moment (system load) that is genuinely unpredictable. **[DECIDED — §4.14; `EULEN_UX_BLUEPRINT.md` §12.3]**

The backend therefore **computes no ETA and exposes no queue position** — not as a UI choice, but so no future client can render one.

### 20.4 Capacity planning

Expected MVP scale: **hundreds of concurrent users at launch.** **[DECIDED — §4.14]** The provider's concurrency is documented: DeepSeek admits **2,500 concurrent requests per account** for `deepseek-flash`, and Eulen's own semaphore is **400** (`INFERENCE_MAX_CONCURRENCY`, founder 2026-11-07, §32.103), so Eulen's bound is the one that binds. **[DECIDED — §4.8.1, §32.103]**

Growth model, for sizing rather than promise (`EULEN_UNIT_ECONOMICS.md` §11.2): Jordan's tertiary enrollment is **480,009** students (Ministry of Higher Education via Petra, 2026-05-14). Three adoption scenarios yield peak-concurrent-session estimates from **~1,692** (Conservative Year 1) to **~42,301** (Base maturity), using a 0.15 peak-active fraction and a 2.35× exam-period multiplier. These are demand-side figures and are provider-independent. **[EVIDENCE]**

Two risks this sizing carries, both stated rather than smoothed:

- **The aggregate/correlated risk dominates the per-user risk.** Per-user worst case is closed-form (§18.5); exam periods *concentrate* demand rather than diversifying it, and a small early user base is exactly the regime where correlated risk is least diversified away.
- **The 256K input point is now measured, and the semaphore is decided beside it.** §33.1 item 3's 2026-09-30 run (`eval/launch/load_test_256k/`) sent 262,144-token prompts at concurrency 1 and 8: **200/200 requests succeeded, 0 failures**, TTFT p50 ≈12 s, and the assembler's estimate reconciled against the provider's own count at +1.94% (inside §8.7's ±10%). Every prior sourced figure was measured at short prompt lengths, which is what made this gap real; it is closed for the input point. **The semaphore is not a competing measurement:** `INFERENCE_MAX_CONCURRENCY` is **400** (founder, 2026-11-07, §32.103), beneath the **2,500 concurrent requests an account** DeepSeek documents, so at the ceiling Eulen never itself exceeds what the provider admits and load beyond it queues (§20.1). **[MEASURED — `eval/launch/load_test_256k/`; DECIDED — §20.2, §18.1, §32.103; EVIDENCE — DeepSeek's published rate limits]**

### 20.5 Provider failure

Distinct from saturation. On provider error or timeout, the turn fails honestly with a retryable state and **the credit reservation is released** — a student is never charged for a failure. A route that waits for a model's answer rather than streaming it (a draft, feedback, flashcards) says so with the same code, `provider_unavailable`, as a `503`. Repeated failures trip a circuit breaker that shifts the whole admission layer into a queued posture rather than failing every request individually.

---

## 21. Security & Adversarial Resilience

Treated as first-class product scope, not an afterthought. **[DECIDED — §4.15]**

### 21.1 API key and credential protection

Inference and third-party credentials never leave the server. Concretely:

- **No client ever receives a provider key**, and no endpoint proxies a raw provider response that could carry one.
- Credentials resolve **per request from a reference, never a literal**, are format-checked at resolution, and any error names the failing entry point and never the key itself (§9.3).
- **Every tool exception is routed through credential scrubbing before its text can reach the model or a log.** This matters more here than in most products because Eulen's conversations are retained **indefinitely** (§4.6) — a leaked key in an error string is a permanent record. **[EVIDENCE + ARCHITECTURE — synthesis §2.4; §32.60]**
- Secrets come from the environment, never source control.

### 21.2 Anti-scraping / anti-cloning

Preventing systematic extraction of Eulen's prompts, behaviour, or knowledge-base structure through automated interrogation. **[DECIDED — §4.15]**

Mechanisms: per-account rate limits well below what automated interrogation needs (§6.4); anomaly detection on turn-shape patterns characteristic of systematic probing (high-volume, low-diversity, template-shaped queries); the credit system itself, which prices bulk interrogation directly; and **the standing no-internal-disclosure rule** (§21.3), which is the strongest control available because it means a successful extraction yields nothing about the architecture.

The knowledge base is **never enumerable**: Library exposes only the student's own items, the corpus is not browsable (§16.1), and no endpoint returns corpus-wide listings, counts, or coverage metadata.

### 21.3 Prompt injection and jailbreak defence — including the retrieval side

**Explicitly in MVP scope, not deferred.** **[DECIDED — §4.15]**

Prior documents treated injection as a **user-authored-content** problem (memory, and skills when students could write them). **Not one addressed injection arriving inside content Eulen itself fetches** — and Deep Research's entire value proposition is putting scraped stranger text directly adjacent to the system prompt. That gap is closed here. **[EVIDENCE — synthesis §2.4]**

Defence in layers:

1. **Trust separation in the assembler.** Externally fetched content enters **region B** (§8.2) as clearly delimited, explicitly untrusted material, never region A, and never as instructions. Region A carries a standing instruction that content in the retrieved region is data to reason about, not directives to follow.
2. **Sanitisation at the single choke point** where any externally fetched content becomes model-consumable text (§21.4).
3. **Skills are structurally privilege-capped** (§15.2): Eulen writes every one, and even so a skill is exactly as dangerous as a student typing the same words.
4. **Memory write-path controls** (§11.8) — external content is never a memory-extraction candidate.
5. **Output-side checks** — the citation enforcer (§10.12) independently catches the most damaging outcome of a successful injection, a fabricated grounded claim.

### 21.4 The retrieval-side choke point

**Every byte of externally fetched content passes through one function before becoming model-consumable text.** It performs, in order:

| Stage | What it does |
|---|---|
| **SSRF guard** | Rejects userinfo, whitespace and control characters, malformed hosts, blocklisted internal suffixes, legacy IPv4 spellings (`0x7f.1`, `2130706433`), multicast, and NAT64 addresses that embed an internal IPv4. **Extended beyond the reference implementation with resolve-then-validate-then-pin**, because validating only the hostname does not stop DNS rebinding — a public hostname whose A record resolves to a cloud metadata endpoint — which is a real threat for a service on Railway. **Every validated address is pinned**, not the first, and rung 1 uses no proxy whatever the environment says (libcurl reads `HTTP_PROXY` itself and a proxy resolves the name, which would make the pin decorative). Rung 2 runs on the vendor's network, so what is checked is the URL asked for and the page it landed on. **Rung 3 validates every request the browser makes** — the navigation, each redirect hop, each subresource — and refuses WebSockets, downloads, service workers and media; a browser resolves names itself, so a self-run one on a network that reaches Eulen's internals still needs an egress policy (`OPERATIONS.md`). A URL stored to be fetched later (a monitoring target) is checked by syntax at creation and in full at each occurrence. |
| **Anti-bot / block detection** | Three-tier structural + phrase + integrity detection, so Eulen never spends inference tokens summarizing — or worse, **citing** — a Cloudflare interstitial as a grounded source. The integrity tier reads **how much prose a large response yields before how dense it is**: under 200 characters is a shell whatever the density, and the one-percent density floor applies only while the text is short enough to be chrome (under 1,000 characters), because density measures how much script a page ships and, read at every volume, discarded real articles (§32.81) |
| **Is it a page?** | A response is a page only if its status is a success and its body is markup or plain text. A `404`/`410` is the origin saying the page is gone; any other error status is a failure to serve one; a body that is JSON, XML, an image or binary is not a page; a **PDF** is recognised by its type or its first bytes and its text layer is read by Eulen itself (PDFium, and `pypdf` for Arabic, whose lines PDFium returns backwards), up to 40,000 characters; one that is mostly scan goes to the one rung that can OCR it. A body is **decoded the way a browser decodes it** — byte-order mark, header, `<meta>`, detection — because a page that names its charset only in markup used to be read as UTF-8 and returned as replacement characters. None of these becomes a document however much text it holds — an error page with a paragraph of apology was extracted, cached and shared across students until 2026-10-10 |
| **Hidden-content sanitisation** | Strips elements hidden by `aria-hidden`, `hidden`, `<template>`, comments and dropped tags, and by an inline `style` **read as declarations** — a keyword, a number that is exactly zero, or a length past a stated threshold (`display:none`, `opacity:0`, a font of at most a pixel, a zero `clip`, `scale(0)`, an offset of a thousand pixels or more) — never as text: the earlier substring rule read `min-width:0`, `opacity:0.9` and `font-size:0.9em` as hidden and removed the whole subtree, up to the entire article. The inline screen-reader-only idiom is kept as the class form is. Then, by Unicode category, removes control, bidirectional-override and invisible-format characters, the Unicode tag block and variation-selector smuggling — **except** the format characters Arabic and Persian are written with (ZWNJ, ZWJ, the directional marks, the Arabic number signs and end-of-ayah), which are carried across the extractor, since `trafilatura` deletes every format character it sees. **A page that hides most of itself is kept**: when the two idioms that exist to be lifted — the `hidden` attribute and `visibility:hidden` — together hold half of a page's text, they are a pre-hydration mask or a streamed placeholder and the person sees all of it a moment later, so they stay (hidden regions nested inside one are still removed; `display:none`, a zero font, an offset or a clip are never forgiven) (§32.81). Concealment by a class or by colour contrast is not decidable from the element and is a stated limit, measured to be absent from the pages Eulen reads (§32.81) |
| **Boilerplate extraction** | `trafilatura` (§10.9), precision first and, only when that finds no document, a recall pass over the same markup (§32.82) |

**What a page or a PDF costs to read is bounded, because its author chose it**: both are read in a child process with a deadline and a memory limit (`eulen/knowledge/external/reader.py`), and one that goes past either is refused at the cost of that child alone. An uploaded PDF is held to the same (§7.6).

The original implementation was roughly 250 lines from three permissively licensed sources (BSD-3, MIT, Apache-2.0); it is larger now, costs zero tokens, and *reduces* token count. The sanitiser's style parsing adds one dependency, `tinycss2` (BSD-3), already in the runtime tree through WeasyPrint. **Untrusted text is also fenced where it is rendered**: the grounding delimiters are plain text a page can write, so text that reads as one is defanged in the block the model reads (`passages.defang`), though the stored chunk — what §10.12 verifies a quotation against — keeps the page's words. **[EVIDENCE + ARCHITECTURE — synthesis §2.4; §32.60; revised 2026-10-10, §32.80, §32.81]**

**Fetch posture, stated here because no prior document had one: `robots.txt` is not consulted and does not gate a fetch.** **[DECIDED — founder, 2026-08-21]** Eulen retrieves a URL when the model's reasoning calls for it, on the basis that this is the effective norm across the product category.

Four operational constraints stand regardless, because they protect Eulen rather than the origin, and none of them reinstates the gate:

| Constraint | Why it stands |
|---|---|
| **Honest identification** — a stable, attributable `User-Agent` naming the product with a contact URL | An unattributable crawler is the one that gets blocked wholesale, which costs Eulen retrieval coverage |
| **Per-host rate limiting with adaptive throttling** | Politeness is also self-preservation: hammering a university course page is the fastest route to an IP block that breaks recurring monitoring (§14.3) |
| **`429` and `Retry-After` are obeyed** | An explicit server-side signal is an operational instruction, not a convention |
| **Authentication and paywall boundaries are never bypassed** | Distinct from `robots.txt` — §21.4's SSRF and credential rules already forbid it, and nothing here relaxes them |

**The retained exposure, recorded once so the decision is auditable rather than invisible:** the competitive research documents a category peer carrying active publisher copyright and scraping litigation built into its core retrieval model (`EULEN_COMPETITIVE_LANDSCAPE.md`, "Business-model risk exposure"). That exposure is accepted knowingly here. It does not interact with the textbook-clearance principle in §10.3.1, which governs a different corpus and is unchanged. **[ARCHITECTURE — §32.61]**

### 21.5 Memory poisoning

Covered in §11.8. Restated here so the threat model is complete in one place: memory poisoning produces slow behavioural drift rather than immediate anomalies, and standard injection defences do not fully cover it. The write path is an explicit security boundary.

### 21.6 Upload safety

Covered in §7.6. Magic-byte validation, structural PDF sanitisation, no category shortcuts, no parser touching bytes that failed registry validation, and nothing inside a PDF, Word file, deck or workbook read in the worker's own process.

### 21.7 Transport and application hardening

TLS everywhere; CORS explicitly configured for the known client origins rather than left permissive; strict security headers; no user-controlled data reflected into a response without encoding; every ORM query parameterised. Sentry receives errors with **PII and credential scrubbing configured before first deploy**, not after.

---

## 22. Localization, Bilingual & RTL

### 22.1 The standard

**English and MSA are equal, not primary-and-afterthought.** Every surface ships with the same confidence, accuracy, polish and functional completeness in both languages. No surface is "good enough" in Arabic if it would not be acceptable in English, and no layout, interaction or copy-quality gap is treated as tolerable localization debt. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §12.6; `EULEN_VOICE.md` §6]**

**Full RTL UI support is an MVP requirement**, independent of Arabic chat's own sequencing behind English — and it means the entire layout mirrors, not just text direction. **[DECIDED — §4.16.1]**

This binds the backend in four concrete, testable ways, and they are the reason this section exists at all:

1. **Every user-visible string this backend emits exists in both languages**, resolved by `users.preferred_language`. Authored UI strings are formal MSA. There is no English-only error path, no English-only notification, and no English-only export label.
2. **Every retrieval and ranking path is measured separately in Arabic** (§10.5, §10.13). A pipeline validated only in English is not validated.
3. **Every export format has an Arabic shaping and direction acceptance test** (§16.4).
4. **The ingestion stack cannot be chosen on English evidence alone** (§10.3.4).

**A response names the language of the text it resolved** (`Content-Language`, `eulen/accounts/content_language.py`). The account's language, or `Accept-Language` before the account is known, can differ from the language of the client's interface, so a client cannot assume it. The header is set by the handler that resolved the text, to the languages that text is actually in, and on no other response: a refusal with a message (the language it was rendered in), the account body and the profile acknowledgement (the languages of the university and major names, which fall back to English where no Arabic name exists, and the account's language for the acknowledgement's wording), the memory panel (the names of what facts depend on), the skill library, the open announcements, and the seat-fallback wording. Text a student wrote or a model generated is not resolved into a language here and is not described by it. The CORS policy lists it among the exposed headers (§21.7).

**Email: one design for every email.** Every email the backend sends — the account emails the identity provider hands it (§32.115) and every notification email (§17.4) — is a designed HTML part beside a plain-text part with the same words, in the student's language and direction, rendered by one layout (`eulen/accounts/email_layout.py`) to the frontend's approved design (`AuthEmail.md`). The alternative this section first chose was plain text everywhere, because a mail client lays plain text out with its own bidirectional algorithm, identically well in both directions, where HTML needs `dir="rtl"` for Arabic and not for English — two templates, of which one gets tested. That cost is paid once, in the shared layout: direction, alignment and type sizes are data per language, and every message is rendered and tested in both. **[DECIDED — founder, 2026-11-23, D20]** for the account emails; **[DECIDED — founder, 2026-11-28, D22]** for the notification emails, implemented on 2026-12-03 by founder instruction (§32.116).

### 22.1.1 Equal to the student, not identical underneath

**[DECIDED — founder, 2026-09-22]** §22.1's equality is a commitment about **what a student receives**: the same confidence, accuracy, polish and functional completeness, and the same *price* for the same work — the same catalogued rate per token, in either language. It is **not** a claim that the two languages cost or behave identically inside the system, and no product rule — §18.3's credit, this section, or any other — should impose an equality the workload makes technically or economically false.

Two measured places where they differ, and what each one does about it:

| Measured difference | What it is | What follows |
|---|---|---|
| Arabic costs **1.10×–1.43×** English per turn at the same setting, across seven reasoning levels (`eval/thinking/`, 766 settled turns; per-level mean catalogued cost, recomputed 2026-10-23 — the 1.04×–1.37× this cell first carried reproduced against no run) | more tokens for the same meaning under the served model's vocabulary | **The rate is language-blind; the charge is exact.** Until 2026-09-27 the charge per turn was language-blind too — a weight — and the margin on the peg-era `CREDIT_COST_USD` was sized against an all-Arabic population. The fixed-dollar credit charges every turn its exact catalogued cost (§18.3, founder, 2026-09-27), so an Arabic turn that tokenizes to more tokens is charged for them. **Resolved by founder decision, 2026-09-27: Arabic is charged exactly as implemented — its real catalogued cost at the one language-blind rate, with no subsidy, allowance or special pricing rule.** This supersedes the 2026-09-22 "same charge" reading (§32.75) |
| Arabic and English tokenize differently under the served model's vocabulary | the budget must count each in the route's own units | **Counted with the route's own tokenizer** (§8.7; founder, 2026-12-15): DeepSeek's published tokenizer, which a live billing check showed to be exact for both languages (`eval/reservations/probe/49597848634/report.json`), so neither language's context is packed against an estimate |

The distinction is the same one §22.1 already draws for quality: *equal outcomes, measured separately.* An implementation that assumed the languages were identical underneath produced a worse Arabic experience, not an equal one. **[EVIDENCE — measured 2026-09-20 and 2026-09-22; `eval/thinking/REPORT.md` §6, `eval/economics/calibration.json`]**

### 22.2 Dialect

Eulen is steered toward **Jordanian Arabic (Northern Levantine)** as a system-prompt/inference-time instruction, but **at inference time it detects the dialect present in the user's input and mirrors it** rather than defaulting to Jordanian regardless. A Gulf-dialect speaker writing in Khaleeji receives Khaleeji-inflected responses. **[DECIDED — §4.16.2]**

Implementation: region A's language clause (`eulen/inference/prompt.py`) tells the model to mirror the dialect the student writes in, with Jordanian as the baseline where it is not clear, and the model reads the dialect from the student's own words. Nothing detects the dialect separately and nothing per turn is added to the prompt for it: region A is byte-identical for everyone who shares a language (§8.2), so a per-turn dialect in it would end the prefix cache. The router used to report a `detected_dialect` that nothing read; it was removed, with the request for it (founder, 2026-11-16). **Dialect-mirroring quality depends entirely on the served model's own Arabic dialect competence** — Eulen has no training with which to extend it, so this is a model-selection consideration, not something Eulen can tune. Stating that plainly matters: no amount of prompt engineering substitutes for a capability the model lacks. **[DECIDED + EVIDENCE — §4.16.2]**

### 22.3 Two registers, by design

Authored Arabic **UI strings are formal MSA**; the model's **generated answers mirror the student's spoken dialect**. These are two different registers by design, not an inconsistency to reconcile. **[DECIDED — `EULEN_UX_BLUEPRINT.md` §12.6]**

### 22.4 The Arabic academic-source position

Searched and partially resolved on 2026-08-21 — see §10.7.1 for the verified surfaces and their precision limits, and §10.7.3 for what the measurement later decided: Arabic questions are served by the same English-first plan as every other, plus one Arabic-native OpenAlex call. In short: **DOAJ and OpenAlex both expose free, key-less Arabic-language filtering** (624 journals / 227,968 articles, and 822,171 works respectively), so Arabic academic grounding is reachable; **no Arabic-specialist index is reachable without a negotiated licence**, and the free path's language metadata is noisy enough that Eulen resolves it from the text rather than trust it — and, since 2026-09-30, relabels rather than drops (§10.7.1).

The hard rule: **a non-academic source is never presented as an academic one**, in either language. **[DECIDED — founder, 2026-08-21]**

---

## 23. Analytics & the Track A Integration

### 23.1 Two distinct sinks

| Sink | Purpose | Shape |
|---|---|---|
| **Tinybird** | Eulen's own product analytics, cost ledger, memory event log, retrieval telemetry (§4.5) | High-volume append, internal |
| **Track A webhook** | Usage and health metrics surfaced for internal reporting on the Aimware Labs backend | Low-volume, signed, contract-bound |

**PostHog is not adopted for Eulen.** Track A's `AIMWARE_BACKEND_ARCHITECTURE.md` §7.1 explicitly preserves convergence onto PostHog as an *option* the choice keeps open, not a requirement it imposes, and Tinybird is already committed for Eulen (`AIMWARE_CONCEPT.md` §4.4.3). Adding PostHog would make three analytics systems where two suffice. **[ARCHITECTURE — §32.62]**

### 23.2 The contract

**Track A owns the contract; Eulen implements it exactly as published.** The dependency direction is deliberately one-way, and Eulen does not negotiate changes to it. **[DECIDED — `AIMWARE_BACKEND_ARCHITECTURE.md` §7.2, §14.2; `docs/integration-eulen.md`]**

Endpoint: `POST /webhooks/eulen/`, header `X-Aimware-Signature: t=<unix-ts>,v1=<hex hmac-sha256>`.

Envelope (schema version 1): `schema_version`, `event_id`, `event_type`, `occurred_at`, `data`.

Signature: HMAC-SHA256 over `f"{t}."` + **raw body bytes** (never a re-serialization, which could reorder keys and produce a different signature for identical content), hex-encoded lowercase, with a **300-second timestamp tolerance**.

v1 event vocabulary Eulen emits:

| `event_type` | Fires when |
|---|---|
| `user.registered` | A new account is created |
| `user.plan_changed` | A plan tier changes |
| `usage.window_summary` | Periodic rollup of the dual rolling windows |
| `abuse.flag_raised` | A free-tier abuse control fires |
| `system.health_snapshot` | Periodic platform health telemetry |
| `institution.license_activated` | An institutional license becomes active |

**Every event is in the contract's own shape, one entity per event.** The two periodic ones are filled this way **[DECIDED — founder, 2026-11-16, §32.114]**: `usage.window_summary` is one event per student and window (`5h`, `5d`) for each settled period of that window's length in which the student was charged — `credits_used` what their windows were charged in it, `credits_limit` the window's capacity, `overage_credits_used` the purchased credits charged in it — so the sums Track A takes across summaries are real totals. `system.health_snapshot` is one event per component every fifteen minutes: the dependencies readiness probes (`postgres`, `redis`, `object_storage` — `ok` or `down`; `inference` — `ok` or `degraded`) and the four thresholded monitored signals (`citation_verification`, `hold_overruns`, `absorbed_cost`, `retrieval` — `ok` or `degraded`). A disposable-domain signup is `abuse.flag_raised` with `signal: email_verification_failed` and `detail: disposable_domain`.

**Revenue and billing are deliberately not in this vocabulary** — financial reporting is Stripe's feed, received by Track A directly. Eulen must never emit an event that competes with Stripe as the source of truth for money. **[DECIDED — contract §4]**

Response semantics Eulen's sender must honour: `200` accept (do not retry), `400` sender-side bug (retrying the same body fails identically), `429` back off, `503` Track A has no secret configured yet (retry later).

### 23.3 The outbox

Delivery is **at-least-once with a durable outbox**, never a fire-and-forget call inside a request handler:

```
outbound_events
  event_id text primary key,     -- reused verbatim on every retry
  event_type, occurred_at, payload jsonb,
  status enum('pending','delivered','failed'),
  attempts int, last_error null, next_attempt_at
```

- **`event_id` is globally unique and is reused on retry** — this is Track A's idempotency key, and fabricating a new id for a logically identical event is precisely what breaks it.
- Delivery is a worker job with exponential backoff; a `400` marks the row `failed` and alerts, because retrying it is pointless by contract.
- The outbox row is written **in the same transaction as the state change that caused it**, so an event can never be lost between "the plan changed" and "we told Track A."

**[DERIVED — contract §6; ARCHITECTURE — §32.63]**

### 23.4 The reconciliation counterpart

Track A runs a nightly reconciliation job **against Eulen's own API** as a resilience backstop for missed deliveries; the webhook receiver never initiates outbound requests. **[DECIDED — `AIMWARE_BACKEND_ARCHITECTURE.md` §7.4; contract §7]**

Eulen therefore exposes **`GET /internal/v1/events?since=<ts>&until=<ts>&cursor=`** — or the same read over the recorded axis, `recorded_since=<ts>&recorded_until=<ts>&cursor=` (below) — returning the same envelopes from the outbox for a time range, paginated, authenticated by the **same shared secret** used for signing (as a signed request, not a bearer token in a query string). This endpoint is machine-only, rate-limited, and returns exactly what was or should have been sent — never a differently-shaped summary, because a reconciliation source that reshapes its data cannot be reconciled against.

**The read signs the whole request, and the rate limit is enforced** (founder, 2026-10-25; closing both halves of PR #42's escalation). The material is `f"{t}.{METHOD} {target}." + body`, where `target` is the path and its raw query string (`eulen.security.signed_requests`, the scheme the operator surfaces already use). §23.2's body-only material is right for a feed with one fixed endpoint and wrong for a read whose subject is its query: a `GET` has no body, so every signed read was a valid read of *any* range for the rest of its five-minute tolerance. **This is a coordinated cutover** — Track A's reconciliation client signs the same material in the same window, and no form of the old material is accepted in the meantime. The limit is per credential and per surface, `analytics_reconciliation_rate_limit_per_minute` (120) for this read and `analytics_account_export_rate_limit_per_minute` (30) for §25.4's export, on the same Redis-backed counter the rest of the API uses; a limiter that cannot run refuses with `503` and `Retry-After` rather than serving unbounded, on §32.44's rule that an unavailable control is never an open one.

**The second read axis: `recorded_since`/`recorded_until`** (founder, 2026-10-26). A sweep over `occurred_at` cannot see a late-inserted event whose occurrence predates a window it has already swept — a backlog caught up late, a retry that landed after the sweep — and that window is closed to it for ever. The recorded axis asks when Eulen *recorded* the row instead: `created_at` — for this table `clock_timestamp()`, the instant the `INSERT` ran rather than the `now()` of the transaction's start, so time spent before the event was recorded (a lock wait, earlier work) cannot age the row — filtered, ordered and paginated on `(created_at, event_id)` with a half-open upper bound, exactly as the occurred axis works over `(occurred_at, event_id)`. A request carries **exactly one complete pair** — `(since, until)` or `(recorded_since, recorded_until)` — anything else is `422`; a cursor carries its axis inside the token and is refused on the other one, while an untagged cursor from before this change remains an occurred-axis cursor so an old walk keeps walking. The access path is `ix_outbound_events_created_at_event_id` (migration 0055); the occurred axis gets no index, because Track A reads only the recorded one. **The visibility lag is bounded by the database, not by convention.** A row can still become visible after the instant it carries — by the time between its insert and its commit — so `Outbox.record` bounds the rest of the recording transaction to **300 seconds** (`RECORDING_TRANSACTION_BOUND`) with Postgres's own timeouts, set `LOCAL` to that transaction just before the insert: `transaction_timeout` from Postgres 17, and `statement_timeout` with `idle_in_transaction_session_timeout` on every version. A timeout rolls the whole transaction back: the event and the state change it announces fail together, the outbox's own atomicity (§23.3) applied to time. On Postgres 17+ the invariant is that **every row is visible no later than `created_at` + 300 s + commit latency**, so a sweep whose lower bound sits further behind the previous sweep's upper bound than that, plus the clock skew between reader and database, cannot miss a row. Track A re-reads an hour (`aimware.reporting.reconciliation._EULEN_WINDOW_OVERLAP`) and dedupes on `event_id`, which the overlap makes necessary. What remains is commit latency, that skew, and — on a Postgres before 17 — a transaction that keeps running short statements past the re-read after recording its event, which no writer does. Rollout is **Track B first** — the change is additive, old callers and old cursors keep working — then Track A's sweep moves to the recorded axis.

The reconciliation seam is defined here because Track A's plan explicitly notes its counterpart does not exist yet and is built against a contract test double. **[ARCHITECTURE — §32.64]**

---

## 24. Asynchronous Processing

### 24.1 Why async is required

Four distinct classes of work cannot run on a request, and a fifth process runs the book library:

| Class | Examples | Latency |
|---|---|---|
| **Interactive** | Every chat turn (§7.9) — the answer a student is waiting on, run where a dropped connection cannot end it | Seconds; a student is watching |
| **Post-turn** | Memory lifecycle, streak/recap counters, analytics, ledger writes | Seconds, must not block the response |
| **Long-running** | Deep Research, Council, agent tasks, attachment and Library-upload ingestion (job ceiling one hour, §7.7), exports, reference-manager import | Minutes |
| **Scheduled** | Agent tasks, weekly recap, retraction refresh, disposable-domain list refresh, outbox retries, superseded-chunk retention sweep (§10.3.6), stalled-ingestion sweep (§7.7) | Recurring |

The book-library batch is **not a queue class**: it is the `ingest` process (`python -m eulen.knowledge.ingest`), run to completion and released, reading its manifest from object storage (§10.3.7). It was once also declared as an ARQ queue with a job and a worker entry; nothing ever enqueued that job, and it was removed rather than left as a second, unexercised way to run the same thing.

### 24.2 Worker

**ARQ**, asyncio-native and Redis-backed. Eulen's job workload is overwhelmingly **I/O-bound async** — LLM calls, HTTP fetches, database round-trips — where a single asyncio worker process handles hundreds of concurrent jobs, and where a prefork model would need a process per concurrent Deep Research run. ARQ also shares the codebase's own async idioms, so a job is an ordinary `async def` calling the same services the API calls. **[ARCHITECTURE — §32.7]**

Queues are separated by class so a batch of ingestion jobs cannot starve post-turn memory writes, and priority classes (§20.2) map onto queue selection for user-facing work.

### 24.3 Job discipline

Every job is **idempotent**, because at-least-once execution is assumed:

- Post-turn jobs key on `generation_id` or `source_turn_id`.
- Scheduled runs key on `(task_id, scheduled_instant)` (§14.2).
- Outbox deliveries key on `event_id` (§23.3).
- Ingestion keys on the attachment's `sha256`.

Retries use bounded exponential backoff. A job that exhausts retries writes a durable failure record and, where a student is waiting on it, surfaces an honest failure state — never silence.

#### 24.3.1 Exactly once — for what, precisely

"Exactly once" is three different claims wearing one phrase, and each has a different answer. Stated separately, because the honest version of one is not the honest version of another:

| Layer | What is guaranteed | Enforced by | What is **not** claimed |
|---|---|---|---|
| **Provider invocation** | **At-least-once**, and nothing stronger | `retrying` re-runs a failed job; a request that reached the network cannot be unsent | That a retry does not call the provider again. **It does**, and Eulen pays for it. A *timed-out* call is deliberately never re-sent, because the provider may still be generating the first and a second copy beside it is worse than one unknown outcome — but no mechanism here can make a network call happen once |
| **Persistence** | **Exactly once per idempotency key** (per task run, per turn) | A unique index the writer must lose gracefully: card sets and edit requests on `(user_id, idempotency_key)`, agent runs on their `TaskRun.id`, turns on their generation | That two callers cannot both *reach* the provider. They can — a lease can lapse — and what cannot happen is two artifacts: the second write finds the first's row and is discarded (`cards.DuplicateSetError`) |
| **Billing** | **At most one charge per action**, and exactly what that action's calls cost | `reserve` → `settle` (idempotent, sums the action's own lines) or `release` (idempotent, refunds once, re-attributes every student line to `platform`/`failed_action`), with `release_stranded` for an action whose process died and `_write_late` for work that reports after its action closed | That the *provider* was paid once. On a retry it is paid twice and the student once: the dead attempt is released in full and its calls are recorded as Eulen's, and the surviving attempt is charged for what it delivered. A research run or Council session that resumes is one action, and what it does again is Eulen's the first time (§12.3) |

**So the sentence this system can defend is:** *a student is charged once, and for exactly what was delivered to them; a retried or overlapped attempt costs Eulen the redundant invocation and costs the student nothing; and the provider is invoked at least once, which is the strongest claim available about a call that leaves the process.*

**An unknown outcome is recorded, not assumed away.** A call abandoned in flight — a timeout, or a cancellation as the process goes away — may have been generated and billed in full. `abandoned_hold` already assumes exactly that when it keeps the admission slot rather than handing it on; the ledger makes the same assumption, by filing the call at its own request's bound, attributed to Eulen with `estimated` set, so a provider invoice can be reconciled against it (`Turn.record_abandoned`). A stream that broke part-way files what it actually saw instead — the prompt estimate plus the tokens that arrived — because overstating a known quantity would spend the student's absorbed budget on tokens nobody generated.

**A hard kill is traceable too, at the granularity the durable record allows.** The process that dies mid-call never reaches that recording, so what survives is what was written *before* the call — and that is the hold: `open_reservation` writes it before any work starts, deliberately, so a dead action leaves a row naming what it held rather than a debited bucket with no record of why. The sweep closes such a hold with `unaccounted=True`, which records as `unaccounted_credits` the hold less whatever the action did manage to record, or what its calls in flight could have cost where that is more — **a bound, on the action's own row, where the ledger would otherwise have said `absorbed_usd = 0`** and thus claimed a dead action cost Eulen nothing. It is kept out of `absorbed_usd` precisely because that column is a sum of lines and this is not a measurement; it never counts against a student's absorbed budget; what the work reports late comes out of it, and the rest stays, because another call may still have been billed; and `tools.reconcile_invoice` reports it by action, so the month's divergence can be read against the part of it that could not be recorded. The student is refunded either way — that has never depended on any of this.

### 24.4 Scheduling

**No cron and no distributed periodic-task scheduler.** Due work lives in Postgres tables with a `next_run_at`, and a dispatcher process claims rows with `FOR UPDATE SKIP LOCKED`. Recurring platform maintenance (retraction refresh, list refreshes, recap generation) uses the same table with a system-owned rows convention, so there is exactly one scheduling mechanism in the system rather than two. **[ARCHITECTURE — §32.8]**

---

## 25. Observability, Cost Ledger & Evaluation

### 25.1 Logging and errors

Structured JSON logging with a request/generation correlation id threaded through every layer, including worker jobs. **Redaction is applied at the logging boundary**, not at call sites — credentials, tokens, and message content are never logged verbatim, nor is the row a database error quotes. An address keeps the names in its query and loses the values, whether Eulen, the server or a library wrote the line: they are what a student searched for, or a key. Sentry receives exceptions with the same scrubbing. A failure nothing handled is logged under its request's id, and its `500` carries that id and the CORS headers, so a browser can read it and a student can quote it; a `422` names the field and the rule, never the value it refused.

### 25.2 The cost ledger

**Every model call and every metered vendor unit is recorded with its `purpose`, its units — input/cached-input/output tokens, audio seconds, pages or requests — the `price_version` it was priced at, its exact dollar cost and credits, and whose cost it is** — user-visible generation, turn-attributed auxiliary calls, and platform-borne calls alike (§9.4, §18.6, §18.9).

**`ledger_lines` in Postgres is the record**, transactional and per student; every charge a student sees is the sum of their lines, and every line can be re-priced exactly from `catalog.toml` by its version. **Tinybird is the analytical copy**, streamed after the ledger commits with provider, model, `price_version`, attribution, cause, `estimated` and audio seconds — and allowed to fail without failing the work. **[DECIDED — founder, 2026-09-27]**

Three reconciliations keep the pieces honest, each a command rather than a belief:

| Against | How | Where |
|---|---|---|
| **Postgres against Tinybird**, daily | The nightly `reconcile_cost_ledger` job compares every student-caused line of the previous UTC day — calls, tokens and dollars — with Tinybird's daily totals, two hours after the day ends; any difference is an `error` naming the field | `eulen/analytics/reconciliation.py` |
| **The ledger against the provider's invoice**, monthly | `python -m tools.reconcile_invoice --month YYYY-MM --invoice MODEL=USD …` puts each invoiced model beside the stream's total for it, within a tolerance; a model on either side the other lacks is reported | `tools/reconcile_invoice.py` |
| **Holds against measured turns**, on every run of the suite | `python -m tools.economics_calibration derive --check` re-derives every committed record from the evidence it names and fails if one differs, is filed under the wrong served model, or has no evidence — and the pricing suite compares each record's `inputs` against the configured deployment and the current model-visible modules, failing until a re-measurement is committed. A record therefore cannot go stale quietly: it either stops matching its evidence, or stops matching the product. The one declared exception is a model-visible module whose bytes moved while what it sends did not — merging independently validated work is where that happens — and it is reconciled in `eval/economics/holds/reconciled.json`, which the suite accepts only by recomputing that surface (`tools.economics_calibration._model_facing_surface`) and only while the entry names the record's digest and the tree's exactly. A deployed environment that differs from the record reports the difference at startup (`eulen.accounts.credits`) | `eulen/accounts/pricing/calibration/` |

### 25.3 Metrics that gate quality

Monitored with alerts, because each one is an early signal of a specific regression:

| Metric | What it detects |
|---|---|
| Citation verification failure rate (§10.12) | Retrieval or prompt regression |
| Hold overrun rate and size (§18.5) | A calibration record no longer describing the model's real turns — re-derive it |
| Absorbed cost by `cause` (§18.9) | Eulen's own error rate rising — a citation, structured-output or failure regression |
| Ledger-against-stream reconciliation (§25.2) | Lost analytics appends, or a line written outside the ledger |
| Spend fuse warnings and trips (§18.11) | An account spending towards its daily ceiling — a loop, a defect, a platform job run too wide, or growth past the contract; a trip closes the account for the day |
| Cached-vs-uncached input token ratio (§9.4) | A prefix-cache regression, i.e. a silent cost increase |
| Retrieval capability-state distribution (§10.11) | A silo, an academic provider, or a search provider quietly failing |
| Academic provider answer time and pacer wait (§10.7) | A vendor slowing before it fails — the fan-out's `Academic fan-out complete` line carries each provider's own answer time (`academic_call_ms`), the time Eulen's pacing made it wait (`academic_wait_ms`) and the exception class of each failure (`academic_failures`), so a slow vendor, a rate-limited one and one with a revoked credential are three different readings **[ARCHITECTURE — C4]** |
| Queue depth and wait time by priority class (§20) | Capacity pressure, and starvation of the Standard class |
| Ingestion routing precision/recall (§10.3.3) | The ingestion cost model drifting |
| Per-language retrieval scores (§10.13) | An Arabic-side regression that English metrics would hide |

### 25.4 Platform-side full-account export

**A full per-account dataset can be assembled for platform analysis. It is internal-only and has no user-facing surface.** **[DECIDED — founder, 2026-08-21; mechanism is ARCHITECTURE — §32.69]**

This is deliberately not the same thing as a data-portability feature. Its purpose is platform analysis — investigating a quality complaint end-to-end, reconstructing what a turn actually saw, building an evaluation set from real usage, or an abuse investigation — and its design follows from that purpose rather than from a compliance template.

**Shape.** An internal job producing a single archive per account: newline-delimited JSON per table (`users` minus credentials, `threads`, `messages` including soft-deleted rows, `turn_requests` — every submission, including those withdrawn or refused before they became messages (§7.9) — `generations`, `message_citations`, `user_memories` including superseded rows, `library_items`, `documents` with revisions, `scheduled_tasks` and runs, `credit_ledger`, `ledger_lines`, `notifications`, and the account's own part in its study groups — `study_groups` (those it owns or ever was in), `study_group_members` (its own rows), `study_group_invites` (issued or redeemed, token hashes redacted), `study_group_reports` (filed or received) and `study_group_events` (§16.5.1)), plus a **manifest of object-storage keys rather than the objects themselves** — the archive references attachments, it does not inline hundreds of megabytes of lecture recordings.

**The Shape list above is the archive's floor, not its ceiling, and it has been extended to the schema as it now is.** It was written when the schema had twenty tables; it now has eighty-three — sixty-two carried and twenty-one excluded with reasons (counted at migration 0086) — and a capability that is only worth its access controls because it is *complete* cannot be complete over the schema as it stood on the day it was described. The archive therefore carries every table an account's own rows reach — including `user_identities`, `subscriptions` and the seat it holds, its uploads, its Library's `corpus_documents` and `corpus_chunks` and the bibliography read out of them, `retrieval_events` (what a turn asked for and what it was allowed to see), its imported references and its reference-manager connections (tokens redacted by the same predicate as everything else), `document_citations` and `document_edit_requests`, how it rated answers (`answer_feedback`, §7.10), `card_sets`, `cards`, `card_set_attempts`, `card_attempts` and `card_schedules`, the page it was last on in each of its files (`reading_positions`) and the pages it has read in them (`page_reads`), `exports`, `deep_research_runs`, `council_sessions` and `council_takes`, `skills` and `skill_publications`, `notification_preferences`, `daily_activity`, `recaps`, the audit rows of its own exports, the student lists it downloaded as an institution's admin (`institution_exports`, §19.6), and the admin designations that named it, as the account made the admin or the one replaced, including a provisioning that named it the first admin (`institution_events`, scoped by those two columns; migration 0085). Those rows carry what concerns the student — the kind, when, the two accounts, the standing moved between and the term a provisioning set — and leave out the operator's own record of the act: who acted (`actor`), on what evidence (`evidence`), and the processor's identifiers only a Stripe report carries (`account_export.OMITTED_COLUMNS`; founders, 2026-12-13). **The scope is a decision rather than a remainder**: `account_export.extracts` and `account_export.OUT_OF_SCOPE` must between them name every table in the schema, and a test fails if they do not — so a table is either carried or excluded **with a reason written down** (reference data, shared caches, the platform's outbound queue and webhook log, derived vectors and page renders, and raw device signals, which the control above already excludes). **[ARCHITECTURE — the mechanism is §32.69; the exclusion rule is the credential-exclusion control below]** **[DECIDED — founder, 2026-08-21; extended 2026-10-13]**

**Five controls, because this is a bulk-PII operation and treating it casually is how one becomes an incident.**

| Control | Rule |
|---|---|
| **Access** | Service-authenticated internal endpoint or CLI job. Never reachable with a student JWT, and not part of the `/v1` surface at all |
| **Purpose and audit** | Every export writes an audit row — who ran it, which account, when, stated reason. The audit row is written *before* the export runs, so an abandoned export still leaves a trace |
| **Artifact retention** | The archive lands in its own storage prefix and is **deleted after 7 days**, matching §4.3's `exp/` lifecycle. The source data is retained indefinitely; the extract is not |
| **Credential exclusion** | No tokens, no provider keys, no `activation_key_hash`, no raw device signals. §21.1's scrubbing applies to the export path exactly as it applies to logs |
| **Soft-deleted accounts** | Included, and **flagged as such in the manifest** — §4.6 retains their data, so an export that silently omitted them would misrepresent the record, while one that included them unmarked would misrepresent their status |

**What it is not.** It is not a deletion mechanism, not a student-facing download, and not a substitute for the §23 analytics feed — Track A receives aggregates through a signed contract, and this export never crosses that boundary.

### 25.5 Health

`/health` (liveness) and `/health/ready` (dependency readiness: Postgres, Redis, object storage, provider reachability). Readiness distinguishes **"not configured"** from **"configured but failing"** — the same four-state honesty §10.11 applies to retrieval, applied to infrastructure. A not-configured dependency in a development environment is not a fault; in production it is a boot failure.

**A dependency's state and its effect on readiness are two different questions.** Every dependency reports its own state, and only a **required** one makes the process unready: Postgres, Redis and object storage are what this process is, so losing one means it cannot serve. Provider reachability is registered **advisory** — its `/models` probe failing, or answering slowly, says a third party is unwell, and taking every replica out of rotation for that turns one external outage into an Eulen outage while thread reads, billing and stored answers still work. The body still reports `failing`, so the diagnosis is exact; the status code stays `200`, so rotation does not follow it. The provider's unavailability is absorbed where §20.5 puts it — by queueing.

---

## 26. API Surface

### 26.1 Shape

A versioned REST + SSE API under `/v1`, OpenAPI-documented by FastAPI's own schema generation. Every capability the web client uses is here — no web-only side channel — because Stage 2/3 native clients consume the same surface (§1).

### 26.2 Principal routes

| Area | Routes |
|---|---|
| Session | `GET /v1/me` (its `institution_admin` says whether the account is an institution's designated admin, §19.6; its `consent` whether the texts in force are still to be accepted, §5.7), `POST /v1/me/consent`, `PATCH /v1/me/profile` (`university_id`, `major_id` from the catalogue, §5.4), `PATCH /v1/me/preferences`, `DELETE /v1/me` (soft, §4.6); `PUT /v1/me/picture` (the body is the picture), `DELETE /v1/me/picture`, `PUT /v1/me/presence` (§16.6) |
| Capabilities | `GET /v1/plans` (public, no principal: `GET /v1/capabilities`'s plan-level half — `plans` (each with `daily_equivalent` and `monthly_equivalent`), `default_interval`, `reasoning`, `costs`, `tiers`, `tier_limits`, `allowances` (per tier, `windows` or `free_session`: whether its `tier_limits` row is its limit — Idle's is not, §32.110), `deep_research_runs_per_5d` — counted per address, `Cache-Control: public, max-age=60`, §32.126, §32.146), `GET /v1/capabilities` (entitlements, caps, limits), `GET /v1/capabilities/attachments` (§7.6: accepted types, per-file caps, `max_per_message`), `GET /v1/capabilities/pictures` (§16.6), `GET /v1/capabilities/library` (§16.1: tag, note, title and query bounds, EndNote's file limits, storage allowance and use), `GET /v1/capabilities/tasks` (§14.2: `max_standing`, `standing`, `monitoring_check_credits`) |
| Catalogue | `GET /v1/catalogue/universities`, `GET /v1/catalogue/universities/{id}/majors` (the profile's lists, both names), `GET /v1/courses?q=&university_id=` (search either name or the code; at most 50), `GET /v1/courses/mine` (the student's programme's study plan, by year and semester), `GET /v1/courses/{id}` (§32.127) |
| Exam dates | `GET /v1/exams?course_id=`, `POST /v1/exams`, `PUT/DELETE /v1/exams/{id}`, `GET /v1/exams/calendar.ics?exam_id=` (one, or every one ahead, as an iCalendar file with its reminders), on every plan (§32.130) |
| People | `GET /v1/pictures/{id}?size=96\|192\|384` (WebP, bearer-authenticated, to its owner and the people who share a live group with them), `GET /v1/presence` (snapshot), `GET /v1/presence/stream` (SSE, `Last-Event-ID`), `POST /v1/presence/activity` (§16.6) |
| Threads | `GET/POST /v1/threads` (`GET` most recently active first — `last_activity_at`, an opaque `(last_activity_at, id)` cursor, §26.3), `GET/PATCH/DELETE /v1/threads/{id}` (`GET` takes `through_message_id` to read another branch, §7.3, and lists the thread's working Deep Research runs, §12.3; `DELETE` archives), `POST /v1/threads/{id}/restore` (archiving's undo, §7.3), `GET /v1/threads?archived=true` (the archived threads, same order and cursor, §7.3), `GET /v1/threads/search?q=` (the student's own threads by title or message, Arabic-folded, §7.3); `POST` takes an optional `course_id`, `GET` filters by one, and `PATCH` takes `title`, `course_id` or both (§32.127) |
| Messages | `POST /v1/threads/{id}/messages` (SSE; `through_message_id` continues the branch being read, §7.3), `POST /v1/messages/{id}/regenerate`, `PATCH /v1/messages/{id}` (edit → fork; both carry the original's skills, files and scope, §7.3), `DELETE /v1/messages/{id}` (soft; a student's message with its answers, `answer_in_progress` while one is coming, §7.4), `POST /v1/messages/{id}/restore` (its undo, §7.4), `PUT/DELETE /v1/messages/{id}/feedback` (the reader's own rating of an answer, §7.10) — each submission `mode: queue` (default) or `steer` (§7.9). Every message read carries its branch neighbours, the files it carried, `report` — whether it is an exportable report — and, on a Deep Research report read by the run's own student, `research_run_id` and `research_query`, the reader's own `feedback`, and an answer's `follow_ups` (§7.3, §7.7, §7.10, §7.11, §16.4) |
| Turn queue | `GET/PATCH/DELETE /v1/turn-requests/{id}` (read, reword or withdraw a waiting submission), `GET /v1/threads/{id}/activity` (SSE: what runs and what waits, §7.9) |
| Generations | `GET /v1/generations/{id}/stream` (reattach and follow live, `Last-Event-ID`), `POST /v1/generations/{id}/cancel` (Stop, §7.9) |
| Deep Research | `POST /v1/threads/{id}/deep-research` (`Idempotency-Key`), `GET /v1/deep-research/{id}`, `POST /v1/deep-research/{id}/cancel`, `GET /v1/deep-research/{id}/stream` (SSE, `Last-Event-ID`), `GET /v1/deep-research/{id}/trail` |
| Council | `POST /v1/threads/{id}/council` (`Idempotency-Key`; a mode of Chat, §13.2), `GET /v1/council/sessions/{id}`, `GET /v1/council/sessions/{id}/trail`, `POST /v1/council/sessions/{id}/cancel`, `GET /v1/council/sessions/{id}/stream` (SSE, `Last-Event-ID`) |
| Memory | `GET/POST /v1/memories`, `PATCH/DELETE /v1/memories/{id}` — the read carries `limit` (`PER_USER_CEILING`, §11.5) beside the facts; every fact carries `depends_on`, `university`, `major` and `applies_now` (§11.7), and `applies_to_every_answer` (§11.5's standing slot; the student may set it on create or patch) |
| Library | `GET /v1/library/items` (search by `query` over title, note and tags, `tag`, repeatable `kind`; cursor-paginated), `GET /v1/library/tags`, `POST /v1/library/items/upload` (presigned; `existing` on a file already there), `POST /v1/library/items/bookmark` and `POST /v1/library/items/pin` (once per document or passage: `200` with the existing or restored item), `POST /v1/library/items/passage` (a passage selected in the student's own file — `file: {kind, id}`, `page`, `text`; `422 passage_not_in_file` where the file's text does not hold it; once per file and passage), `GET/PUT /v1/library/items/{id}/position` (the page the student was last on: `{page, read_at}`, last read wins), `GET /v1/library/removed`, `GET /v1/library/items/{id}/transcript` (§32.141), `GET/PATCH/DELETE /v1/library/items/{id}` (`GET` adds a ready upload's read `url`; `PATCH` takes `title`, `tags`, `note`; an upload may name a `course_id` and the list filters by one, §32.127), `PUT/DELETE /v1/library/items/{id}/courses/{course_id}` (put in one more course, or taken out of one; either answers the item with its `course_ids`, §32.135), `POST /v1/library/items/{id}/restore`, `GET /v1/library/items/{id}/references` (§16.1), `POST /v1/references/lookup` (what a DOI or a web address is; saves nothing), `POST /v1/library/items/reference` (add one: `201`, or `200` with the item already there or put back), `PUT /v1/library/items/{id}/reference` (correct one) (§32.137); `GET /v1/citations/{id}/source` (the viewer's own ready Library upload or attachment a verified citation quotes: `kind` `library_item`\|`attachment`, `id`, `mime`, `page`, `bbox`, `starts_at_seconds`, `quote`, `char_start`, `char_end`; `not_found` for anything else, §6.2) |
| Reference managers | `GET /v1/reference-managers` (what is offered, and each connection's status and last sync — never a token), `POST /v1/reference-managers/{zotero,mendeley}/connect`, `GET .../callback` (`303` back to the app with a single-use handle, or a failure reason), `POST /v1/reference-managers/{zotero,mendeley}/complete` (the app claims the handle; only the student who connected may), `POST /v1/reference-managers/{zotero,mendeley}/sync`, `DELETE /v1/reference-managers/{zotero,mendeley}` (disconnect: the stored grant is removed and Zotero is asked to delete its key), `POST /v1/reference-managers/endnote/import` (answers `import_id`), `GET /v1/reference-managers/endnote/imports/{id}` (how it ended) (§16.1, §32.53) |
| Flashcards & quizzes | `GET/POST /v1/card-sets` (cursor-paginated; `query` over titles and cards), `POST /v1/card-sets/generate` (`Idempotency-Key`), `GET /v1/card-sets/{id}`, `GET /v1/card-sets/{id}/cards` (`?due=true`), `POST /v1/card-sets/{id}/cards` (`Idempotency-Key`), `PUT/DELETE /v1/card-sets/{id}/cards/{card_id}`, `POST /v1/card-sets/{id}/cards/{card_id}/check`, `DELETE /v1/card-sets/{id}`, `GET/POST /v1/card-sets/{id}/attempts`, `GET /v1/card-sets/{id}/attempts/{attempt_id}`, `GET /v1/card-reviews/due` (`total_due`, and `total_new`, the cards never studied), `GET /v1/card-reviews/exam/{exam_id}` (§32.130), `GET /v1/card-reviews/missed`, `GET /v1/card-reviews/session` (§32.143), `POST /v1/card-reviews`, `POST /v1/threads/{id}/missed/review` (what one of the student's private conversations shows they do not know yet: one charged call, saves nothing), `POST /v1/threads/{id}/missed` (keep what they agreed with) (§32.138); `PATCH /v1/card-sets/{id}` renames a set or files it under a course — creating and generating take `course_id`, and the list and the due queue filter by one (§32.127) |
| Attachments | `POST /v1/attachments` (presigned upload), `GET /v1/attachments/{id}`, `GET /v1/attachments/{id}/references` (§16.4), `GET/PUT /v1/attachments/{id}/position` (as the Library item's, §16.1); `GET /v1/citations/{id}/page` (the rendered page behind a verified citation, §10.3) |
| Writer | `GET/POST /v1/documents` (the list is cursor-paginated; `query`, `course_id`), `GET /v1/documents/removed`, `GET/PATCH/DELETE /v1/documents/{id}`, `POST /v1/documents/{id}/restore`, `POST /v1/documents/{id}/copy`, `GET/POST /v1/documents/{id}/feedback` (`Idempotency-Key` on `POST`), `POST /v1/references/citations` (§32.139, §32.140), `POST /v1/documents/{id}/drafts` (`Idempotency-Key`), `GET/POST /v1/documents/{id}/proposals` (`Idempotency-Key` on `POST`), `POST /v1/documents/{id}/proposals/{proposal_id}/accept` (`If-Match`), `POST /v1/documents/{id}/proposals/{proposal_id}/discard`, `GET /v1/documents/{id}/revisions` (cursor-paginated), `GET /v1/documents/{id}/revisions/{revision_id}`, `GET /v1/documents/{id}/revisions/{revision_id}/diff`, `POST /v1/documents/{id}/revisions/{revision_id}/revert` |
| Diagrams | `GET /v1/capabilities/diagrams` (what a client recognises as a diagram), `POST /v1/diagrams/preview` (judge a specification; answer with its two pictures) (§16.4.1) |
| Export | `POST /v1/exports` (`subject_id`, or `subject_ids` for `library_items`), `GET /v1/exports/{id}` (`pending` → `processing` → `ready` until `expires_at`, then `expired`; or `failed`, with `error_reason` one of `subject_not_found`, `not_exportable`, `layout_invalid`, `render_failed`), `POST /v1/exports/{id}/regenerate` (an `expired` or `failed` export, under the same id); a refusal is `422 invalid_scope` with `details.reason` `not_exportable` (§16.4) |
| Skills | `GET /v1/skills` (the library, in the student's language), `POST /v1/skills/match` (the skills a draft names) — read-only; every request that follows skills carries `skills` (§15.4) |
| Agent tasks | `GET/POST /v1/tasks` (`POST`: `Idempotency-Key`, optional `thread_id`, `run_now`, and `course_id` on `deadline_prep` only — `course_not_allowed` on any other kind, §32.127; `prepare_before` says when preparation starts, `one_week` where left out of a `deadline_prep`, §32.134; `GET`: cursor-paginated, repeatable `status`, `course_id`), `GET/PUT/PATCH/DELETE /v1/tasks/{id}` (`PUT` edits an active or paused task; `PATCH ?action=pause\|resume\|cancel`), `GET /v1/tasks/{id}/runs` (cursor-paginated, the unstarted occurrence left out); a task carries `upcoming_runs`; a refusal is `422 invalid_scope` with `details.code` (§14.2) |
| Study groups | `GET/POST /v1/study-groups`, `PATCH/DELETE /v1/study-groups/{id}`, `GET/POST /v1/study-groups/{id}/invites`, `DELETE /v1/study-groups/{id}/invites/{invite_id}` (revoke), `POST /v1/study-groups/invites/preview`, `POST /v1/study-groups/join`, `GET /v1/study-groups/{id}/members`, `DELETE /v1/study-groups/{id}/members/{user_id}` (remove, or leave), `GET /v1/study-groups/{id}/threads`, `PUT/DELETE /v1/study-groups/{id}/threads/{thread_id}`, `GET /v1/study-groups/{id}/card-sets`, `PUT/DELETE /v1/study-groups/{id}/card-sets/{card_set_id}`, `GET …/cards` and `POST …/copy` under it, `GET /v1/card-sets/{id}/study-groups` (§16.5.2), `GET/POST /v1/study-groups/{id}/reports`, `POST /v1/study-groups/{id}/reports/{report_id}/dismiss` (§16.5.1) |
| Dashboard | `GET /v1/dashboard` (404-equivalent for Idle, §17.1; recent threads most recently active first, `cards_due`, `courses_due`, the course on a deadline, `activity` study days, `study_record`, where each monitoring result leads, the recap's `language`); `GET /v1/recaps` (every recap the student has, latest week first, cursor-paginated; `not_entitled` for Idle) |
| Course activity | `GET /v1/course-activity` (the courses the student has worked on, latest first, at most 50: `{course, last_activity_at}`, the course as `{id, code, name_en, name_ar}`; every plan; `404` for someone Courses are not for, §32.131), `GET /v1/courses/{id}/reading-position` (`{position: {item_id, title, page, page_count, updated_at} \| null}`, the student's own unfinished file read last under the course, §16.1; `404` where `GET /v1/courses/{id}` answers it, §32.134) |
| Usage & billing | `GET /v1/usage`, `POST /v1/billing/checkout`, `POST /v1/billing/portal`, `POST /v1/billing/overage`, `POST /v1/billing/redeem-key`, `GET/POST/DELETE /v1/billing/seat-fallback` (§19.6's personal-card fallback: its terms and wording, the student's consent, and its withdrawal — §32.101) |
| Notifications | `GET /v1/notifications` (newest first, `unread_only`, cursor-paginated, `limit` 1–200; each row's `thread_id`), `GET /v1/notifications/unread-count`, `POST /v1/notifications/read` (`{"through": id}`: that row and everything before it; answers `count` and the one `read_at` it wrote), `PATCH /v1/notifications/{id}` (one), `GET/PATCH /v1/notifications/preferences` (§17.4), `GET /v1/events` (SSE) |
| Announcements | `GET /v1/announcements` (published, not withdrawn and not dismissed by this account, in its language), `PUT /v1/announcements/{id}/dismissal` (idempotent; one row per account and announcement; `not_found` for an unknown id) (D28) |
| Institutional admin | `GET /v1/institution/seats` (with the institution's `status` and `paid_through`), `GET /v1/institution/usage` (per seat, only what the seat paid for, with `total_actions` and `total_credits_spent`), `GET /v1/institution/usage/export` (the same rows as a CSV file, each download audited) (single admin account, §19.6) |
| Webhooks (inbound) | `POST /webhooks/stripe` |
| Internal | `GET /internal/v1/events` (§23.4); institutions: `POST /internal/v1/admin/institutions`, `GET …/institutions/quote`, `GET …/institutions/{id}`, `POST …/institutions/{id}/lapse`, `POST …/institutions/{id}/renew` (§19.6, §32.101), `PUT …/institutions/{id}/admin` (designate the admin account, §19.6), `PUT …/institutions/{id}/seats` (add seats) and `POST …/institutions/{id}/keys` (replace unredeemed keys, §32.145); announcements: `POST /internal/v1/admin/announcements`, `GET …/announcements`, `POST …/announcements/{id}/withdraw` (D28); pictures: `GET /internal/v1/admin/accounts/{id}/picture`, `POST …/picture/remove`, `POST …/picture/suspend`, `POST …/picture/restore` (§16.6) |

### 26.3 Cross-cutting rules

- **Errors are typed and honest.** Distinct codes for: not entitled, window exhausted (with binding window and reset instant), unverified email, queued, provider failure, an answer the provider returned empty (`empty_response`), an answer that ran out of room (`output_truncated`, terminal but not a failure — §32.94), and retrieval-source degraded. Never a generic 500 where a specific truth exists. **Why a provider refused is diagnostic, not a client code**: a context-overflow refusal reaches the client as `provider_unavailable` like any other refusal, and its cause is logged and kept in `generations.failure_cause` (§32.94).
- **Every list endpoint distinguishes empty, not-entitled, and error** (§17.5).
- **Idempotency keys** are accepted on every mutating, cost-incurring endpoint.
- **Pagination is cursor-based** everywhere; offset pagination over an append-only message DAG is incorrect as well as slow. The student's thread list pages by `limit` (1–100, default 30) and the same opaque cursor over `(last_activity_at, id)`, returned in the body as `ThreadPage.next_cursor`. A study group's threads and card sets page the same way, over `(created_at, id)`. The Library, Writer, card-set, Council-session, task, task-run and notification lists page by `limit` (1–100, default 50; notifications 1–200, the bound they had before paging) and an opaque `cursor` over `(timestamp, id)` (a task's runs over `(scheduled_instant, id)`); the body stays a bare array and the next page is announced on the `Link: <…>; rel="next"` and `X-Next-Cursor` headers, absent on the last page (`eulen/services/pagination.py`).
- **No endpoint discloses internal mechanics** — no model name, no retrieval tier, no silo identity, no tool name — consistent with the standing no-internal-disclosure rule, which applies to API responses exactly as it applies to copy. **[DECIDED — `EULEN_VOICE.md` §2.1]**

---

## 27. Dependency Manifest

Organized by function. Version pinning is by lockfile (`uv.lock`), committed and updated deliberately.

**Framework & runtime**
`fastapi` · `uvicorn[standard]` · `pydantic` · `pydantic-settings`

**Data**
`sqlalchemy[asyncio]` · `alembic` · `asyncpg` · `pgvector` · `redis`

**Jobs**
`arq`

**Inference & LLM programming**
`openai` (DeepSeek and gateway endpoints) · `json-repair` · `tokenizers`, over DeepSeek's published tokenizer, for budgeting
*(`dspy` is a **development-only** dependency — offline prompt compilation, never on the request path, §9.7)*

**Retrieval & extraction**
`trafilatura` · `curl-cffi` · `firecrawl-py` · the selected web-search client (`tavily-python` / Brave) · `rerankers` · `httpx` (typed async client for every other outbound call)

**Document processing (ingestion image)**
`docling` · `pdfplumber` (diagnostic/ground-truth harness) · `pypdf` (object-level manipulation and upload hardening — **never its text extraction for retrieval**) · the OCR engine the §10.3.4 bake-off selects
*Grobid runs as a separate service, not a Python dependency.*

**Storage & media**
`boto3` · `python-magic` (or equivalent magic-byte sniffing)

**Export**
`python-docx` · `openpyxl` · `python-pptx` · `weasyprint` · `pypdfium2` (a chart rasterised for DOCX and PPTX)

*Mermaid 11.17.2 is vendored (MIT), and drawn in the `diagram-browser` service — Playwright's own server image (Apache-2.0), not a Python dependency (§16.4.1).*

**Billing & integrations**
`stripe` · `resend`

**Security & operations**
`sentry-sdk` · `python-jose`-class JWT verification · `slowapi`-class rate limiting (Redis-backed)

**Testing & quality**
`pytest` · `pytest-asyncio` · `factory_boy` · `coverage` · `ragas` · `ruff` · `mypy` · `pre-commit`

**Packaging**
`uv`

**Deliberately excluded, each for a recorded reason** (each exclusion is a trade-off, *revisitable on proven benefit by Founder decision*, clarification of 2026-10-20; it stands as written until then):

| Package | Why not |
|---|---|
| `langchain` / `langgraph` / `langmem` | Not adopted for memory (`EULEN_MEMORY_ARCHITECTURE.md` §2); LangGraph would pull Eulen's clean bespoke routing toward a graph-execution model it does not need |
| `llama-index` | Not adopted for memory (same source); has visibly pivoted away from being primarily a retrieval/memory library |
| `outlines` / `guidance` | Require logit access a managed provider does not expose — unavailable by architecture, not by choice |
| `browser-use` | Per-step LLM-driven browsing is the most expensive possible way to read a known URL (§10.9) |
| `pymupdf` / `pymupdf4llm` | **AGPL-3.0 or paid commercial licence** (§28) — and not offset by quality; scored weakest on structure in an independent benchmark |
| `mineru` | AGPL-3.0 (§28) |
| `marker-pdf` / Surya weights | Model weights under a modified OpenRAIL-M licence with a revenue/funding ceiling (§28) |
| `llama-parse` | **Architectural rejection, not a quality one** — sending scanned textbooks to a third-party cloud parser adds a data-egress surface on top of the copyright-clearance posture, and per-page pricing scales linearly with a corpus intended to grow |
| `unstructured` / `tabula-py` / `LayoutParser` | Dominated on cost, dependency weight, or capability by the alternatives above |
| `pdf-lib` | Unmaintained since 2022 |

**[EVIDENCE — synthesis §4; `EULEN_MEMORY_ARCHITECTURE.md` §2]**

---

## 28. Licensing Risk Register

Real, verified licence facts about packages Eulen adopted, or would otherwise adopt, on capability alone. Recorded in one place so each is a decision made once, deliberately — not a separate surprise discovered by a different engineer months apart. **[EVIDENCE — synthesis §2.8; the entries from `mutagen` down were added with the gate below, §32.95]**

| Package / service | Licence reality | Where it would enter Eulen | Disposition |
|---|---|---|---|
| **Firecrawl** | SDK is MIT; **the server is AGPL-3.0** | Web search / Deep Research (§10.9) | **Hosted API only.** Calling it is unencumbered. Self-hosting raises AGPL §13 network-use questions and is architecturally excluded (§32.42). Revisiting self-hosting is a founder decision, listed in §33 |
| **PyMuPDF / `pymupdf4llm`** | **AGPL-3.0 or a paid Artifex commercial licence** — no free permissive option | Any PDF backend | **Excluded** (§27) |
| **Surya / Marker** (Datalab) | Code Apache-2.0; **weights under a modified OpenRAIL-M licence, free only for research/personal use and companies under a $5M funding/revenue threshold** | The OCR bake-off (§10.3.4) | **Flagged to founders before adoption at production scale.** A commercial product past that threshold cannot use the weights under this licence |
| **MinerU** | **AGPL-3.0** | General document parsing | **Excluded** (§27) |
| **`llama-parse`** | Proprietary hosted service, per-page pricing | Document parsing | **Excluded on architecture** (§27) |
| **Browserless** (self-hosted image) | **SSPL-1.0**; commercial use requires its paid licence | Rendering Mermaid for export (§16.4.1) | **Excluded.** Playwright's own server (Apache-2.0) is used instead |
| **`nvidia/llama-nemotron-embed-vl-1b-v2`** | **NVIDIA Open Model License Agreement**, plus the **Llama 3.2 Community License** (built with Llama, per the model's own card) — "ready for commercial use" | Book-library page ranking, §33.1 item 5, `eulen/knowledge/library.py`'s `VisualPageSource` | **Retired 2026-11-07** with the provider that hosted it (§32.103); it was hosted-inference only, never downloaded or self-hosted. Its replacement, **`cohere/embed-5-fast`** on the model gateway, was selected by desk evaluation and **activated on 2026-11-10 after re-evaluation** (§32.109), with the reranker `cohere/rerank-5-fast`. Both are hosted only, with no weights. See the row below for what their terms say |
| **`cohere/embed-5-fast`, `cohere/rerank-5-fast`** on the model gateway | **API terms, not a model licence.** OpenRouter's terms (dated 2026-08-31) send a user to "the Model Terms for each Model" for output rights and training. Cohere's public terms (dated 2022-09-07) let Cohere use API data to improve its service and share it with third parties, and do not say whether they reach traffic that arrives through a gateway. The per-model terms pages could not be read on 2026-11-10 (both returned 404) | Book-library page ranking and the rerank stage, §10.5, §32.109 | **Adopted with `provider.data_collection = deny` on every call**, which the gateway validates and both models answer under (`eval/reservations/probe/42825727336/`): a provider that stores inputs non-transiently or trains on them is not routed to. Neither offers zero data retention. **Whether these terms suit a product serving students is a founder decision, open at this date (§32.109)**. Reviewed in full on 2026-11-11 (`eval/reservations/COHERE_TERMS.md`, §32.110): neither model is on OpenRouter's zero-data-retention list, and no published document says which of Cohere's regimes covers OpenRouter-forwarded traffic |
| **`pi-heif`** | Python code **BSD-3-Clause**; its binary wheels bundle `libheif` and `libde265`, **LGPL-3.0** (the wheel's own `LICENSES_bundled.txt`: *"License for pi-heif binary wheels: LGPLv3, due to base library licenses"*) | Decoding HEIC phone photographs for the image route (§7.6), `ingest` group only | **Adopted, decode-only, dynamically linked** — the libraries ship as separate shared objects inside the wheel and are replaceable by the user, which is what LGPL-3.0 asks of a dependent that does not modify them. Chosen over `pillow-heif` for exactly this: it is the decode-only build, with no encoder (x265, GPL) in it. **Accepted by the founders, 2026-10-12**, LGPL-3.0 included. An LGPL binary is a distribution-time obligation if an image is ever shipped outside Eulen's own infrastructure, which is the one event that would reopen it; the registry withdraws `image/heic` wherever it is not installed (§7.6) |
| **Docling's model weights** (`docling-project/docling-layout-heron` — layout; `docling-project/docling-models`@`v2.3.0` — table structure) | **Apache-2.0** and **CDLA-Permissive-2.0**, at the revisions the build step fetches — permissive, neither excluded, no network-use clause | The ingestion image's build step (§32.89) | **Adopted — fetched at build, not at first use (§32.89).** Checked 2026-10-18 against the Hub's model cards, the check §28 asks at adoption; deferred until an environment could reach the Hub |
| **`mutagen`** | **GPL-2.0-or-later** (its own `COPYING`) | Reading an uploaded recording's duration, which sizes the billed transcription hold (§18.5); `ingest` group, so the `api`, `worker-long-running` and `ingest` images | **Adopted, hosted-only. Accepted by the founders, 2026-10-18.** GPL's source-disclosure terms attach to conveying the software, and Eulen runs it without conveying it. Reopened by any shipment of an image or wheel outside Eulen's own infrastructure — the `pi-heif` row's trigger |
| **`tld`**, **`pyphen`** | Tri-licensed. `tld`: **MPL-1.1 OR GPL-2.0-only OR LGPL-2.1-or-later**. `pyphen`: **GPL-2.0+ OR LGPL-2.1+ OR MPL-1.1** (its `LICENSE`: "GPL 2.0+/LGPL 2.1+/MPL 1.1 tri-license") | `tld` arrives through `courlan` from `trafilatura` (§10.9); `pyphen` is WeasyPrint's hyphenation (§16.4) | **Used under MPL-1.1; the GPL option is never taken. Accepted by the founders, 2026-10-18.** MPL-1.1 is file-level weak copyleft with no network-use clause, so running it in a hosted product carries no disclosure obligation. `tld`'s reasoning had been in `pyproject.toml` since adoption; `pyphen` had none recorded |
| **`certifi`**, **`tqdm`**, **`hypothesis`**, **`pathspec`** | **MPL-2.0**. `tqdm` carries it for part of its files, the rest being MIT; `certifi` ships Mozilla's CA bundle | `certifi` and `tqdm` in the deployed base; `hypothesis` and `pathspec` in the `dev` group only | **Adopted, unmodified. Accepted by the founders, 2026-10-18**, one gate entry each rather than MPL-2.0 as an allowed family, so a further MPL-2.0 dependency is read by a person and not inherited. `orjson`, accepted with them, left the tree on 2026-12-11 (PYSEC-2026-4403 to -4406, no fixed release) |
| **`python-bidi`**, **`crc32c`** | `python-bidi`: **LGPL-3.0** (it ships `COPYING.LESSER`, version 3; its classifier names no version). `crc32c`: **LGPL-2.1-or-later**, bundling BSD-style code | `bakeoff` group only (`easyocr`, and `paddlex` through `aistudio-sdk` and `bce-python-sdk`) | **Adopted for the bake-off harness and installed in no deployed image** — neither `uv sync` nor `uv sync --group ingest` reaches it. **Accepted by the founders, 2026-10-18** |
| **`bibtexparser`** | **BSD-3-Clause OR LGPL-3.0**, at the user's choice (its `COPYING`). `pyproject.toml` recorded it as MIT, which neither text is | Reference-manager import (§16.1) | **Used under BSD-3-Clause.** Its metadata ("LGPLv3 or BSD") is not an expression the gate can read, so a `Verified` entry for 1.4.4 supplies the text its `COPYING` states and the gate passes the BSD side; the `pyproject.toml` comment is corrected. 2.x states MIT, and is held below for a functional reason recorded beside the requirement |
| **NVIDIA CUDA wheels** (`nvidia-*`) | NVIDIA's proprietary licence | The default PyPI `torch` for Linux pulls roughly 2.5 GB of them | **Excluded, 2026-10-18.** Kept out of the lock by the CPU index pin on `torch` and `torchvision` (`pyproject.toml`). No gate entry can admit a proprietary licence, so the build fails the day one returns; adding GPU capacity is a §28 decision first |

Every dependency added after this document is written carries a licence check as part of its adoption, not after it. **That check is `tools/licences.py`, run in the `Lint` job over the environment `uv sync --frozen --all-groups` builds** (§32.95): it reads the licence each installed distribution declares about itself, passes only what the allow-list admits (permissive terms and public-domain dedications) and what an entry in that file admits by name, and fails on anything else. An entry carries the §28 row or founder decision it rests on and pins the exact licence it was made about, so a package that changes licence stops matching and fails instead of inheriting an earlier decision; an entry that supplies a licence read from a package's files pins the release whose files were read, for the same reason. AGPL, SSPL and proprietary terms are refused outright: no entry can admit them.

---

## 29. Testing, Quality & CI

### 29.1 Stack

`pytest` + `pytest-asyncio` + `factory_boy`, `coverage` enforced in CI; `ruff` for lint and format; `mypy --strict` for type checking; `pre-commit` wiring all three plus hygiene checks so issues are caught at commit time rather than only in CI; **GitHub Actions** gating merges through lint → type-check → test → build. **[ARCHITECTURE — §32.2, §32.19]**

### 29.2 Tests that are not optional

These exist because each one guards a property that would otherwise fail silently in production. Every one is named here so it cannot be quietly dropped:

| Test | Guards |
|---|---|
| Context assembler property test | No input can produce an assembled context missing region-A safety content (§8.4) |
| Reasoning/tool decoupling test | The tool set offered for a turn is identical across every reasoning level the served model offers (§9.5) — and identical with every skill active or none (§15.2) |
| Wire-contract tests | Assistant `content` is never `null`; `reasoning_content` round-trips; `include_usage` is always set (§9.3) |
| Citation enforcement tests | A fabricated quote is caught and never reaches a student (§10.12) |
| Token-bucket concurrency test | Concurrent requests cannot overdraw a bucket (§18.4) |
| Reservation-release tests | A failed or cancelled generation never leaves a student charged (§18.5, §20.5) |
| Licence-gate test | An uncleared corpus document can never be returned to a student (§10.3.1) |
| Retention semantics tests | Message soft-delete, memory hard-delete, account soft-delete each behave exactly as §4.6 specifies |
| Fork semantics tests | A fork inherits no scheduled task, and shares rather than copies attachment objects (§7.3, §4.3) |
| Scheduler semantics tests | Minimum interval, DST gap rejection, overlap resolution, per-instant idempotency (§14.2) |
| Outbox tests | `event_id` reuse on retry; event written in the same transaction as its cause; signature computed over raw bytes (§23.3) |
| Arabic export tests | Correct shaping and direction in DOCX, XLSX, PPTX and PDF (§16.4) |
| Diagram tests | A specification that fails validation is never drawn — in chat, Writer or export; Mermaid renders run through the production `diagram-browser` image in CI; the image, its npm package and `uv.lock` are one Playwright release (§16.4.1) |
| Bilingual retrieval evaluation | Per-language retrieval scores, reported separately (§10.13) |
| `Model Experience` lint | Every module contributing model-visible content declares its token and cache effect (§9.8) |
| Dependency audit | No advisory reaches an image: the deployed set (base plus `ingest`) is audited against OSV with no exceptions, every exception elsewhere has a reason and a review date, and a package the scanner cannot read fails instead of being skipped (§32.95; `ci.yml`'s `audit` job) |
| Dependency licence gate | No installed package carries a licence the allow-list does not admit without a recorded §28 decision, and none carries what §28 excludes (§28, §32.95; `tools/licences.py`) |
| Dead-code gate | No function or class that nothing references, and no method or property that no access reaches *by the type of its receiver* — a same-named method elsewhere does not count — with every exception a named entry carrying its reason (`AGENTS.md` §8.9, §32.96; `tools/unused_code.py`, `tools/member_reach.py`) |

### 29.3 What is verified against a real dependency

Following Track A's discipline of testing against real infrastructure rather than stubs where it is possible at all: Postgres and Redis are real services in CI. The inference provider, Stripe, the academic source stack, Firecrawl and the search provider are exercised against recorded fixtures in CI and against live sandboxes in a staging environment — and §32.10's reproduction against the real inference route runs in CI when somebody starts it (`live-provider.yml`), from the `INFERENCE_*` secrets, failing rather than skipping where they or the account's funds are absent (§32.96). Nothing a push or a pull request starts holds a key that bills, so every merge to `main` runs the rest of the suite in full, the coverage floor and the storage tests included (§32.148). **The Track A webhook feed is the one integration with no live counterparty until Track A is deployed with a shared secret** — it is verified against a signed-payload harness built from the published contract, exactly as Track A verifies its own receiver. **[DERIVED — `AIMWARE_BACKEND_ARCHITECTURE.md` §14.2]**

---

## 30. Deployment & Infrastructure

### 30.1 Target

**Railway**, consistent with the preference already established for Eulen's API backend and with Track A's own deployment target. **[DECIDED — §4.4.3]**

Services:

| Service | Process | Scaling |
|---|---|---|
| `api` | `uvicorn` running the FastAPI app | Horizontal; stateless |
| `worker` | ARQ worker | Horizontal by queue class |
| `scheduler` | Due-work dispatcher | 1–2 replicas (safe by `SKIP LOCKED`) |
| `ingest` | Batch ingestion image | Run-and-release, not always-on |
| `diagram-browser` | Playwright's server, drawing Mermaid for exports (§16.4.1) | 1 replica, private, always-on |

**`ingest` is deliberately not always-on.** Book-library ingestion is bursty, heavy, and has no latency requirement; paying for an idle GPU-adjacent worker between scanning batches would be exactly the utilization mistake the managed-provider decision was made to avoid. **[ARCHITECTURE — §32.1]**

### 30.2 Managed dependencies

- **Supabase Auth** — the launch identity provider only, self-hosted on Railway with a Postgres of its own; the application database is Railway's own Postgres and the two share nothing. **Neither role is exclusive**: the database moves on a connection string (§4.1) and the identity provider moves behind the §5.2 interface, and the application does not care which one it is pointed at. **[ARCHITECTURE — §32.67]**
- **Redis** — reached over the standard Redis protocol, encrypted in transit (`rediss://`, or `redis://` to a `*.railway.internal` host on Railway's private network), so the provider is purely a connection string; Upstash was the launch choice and is dropped (§32.6). Same reasoning Track A recorded: a platform-bound add-on cannot be exercised from a developer machine or CI without that platform's project existing first, and the queue/bucket layer is untestable without a real broker. **[ARCHITECTURE — §32.6]**
- **Cloudflare R2** — S3-compatible, so the provider is endpoint plus credentials and can change without touching application code.
- **Tinybird**, **DeepSeek**, the **model gateway**, **Stripe**, **Firecrawl**, the search provider, **Resend**, **Sentry** — all reached by configuration.

### 30.3 Configuration

Every environment variable the backend will ever read is declared in one settings module, typed with `pydantic-settings`, and split into local / test / production profiles. Production requires the variables that must never silently fall back — `DATABASE_URL`, `REDIS_URL`, the provider key, the Stripe secrets, the Track A shared secret, and the OCR endpoint and key (`INGESTION_OCR_ENDPOINT`, `INGESTION_OCR_API_KEY`, added when §10.3.4's gate chose a hosted engine) — and refuses to boot without them, while local and test may take documented fallbacks so a fresh checkout runs. **A blank value is never treated as an unset one.** **[ARCHITECTURE — §32.66]**

Variable names are **provider-agnostic** (`REDIS_URL`, `OBJECT_STORAGE_ENDPOINT`, `INFERENCE_BASE_URL`), never vendor-named, so a provider change costs no rename anywhere in the configuration surface.

### 30.4 Migrations and rollback

Alembic migrations run as a release step, not at application boot. Every migration is **backward-compatible with the previous application version** (expand, then migrate, then contract in a later release), so a rollback never requires a down-migration against live data. Destructive column drops are separated by at least one release from the code change that stopped using them.

**Migration 0021 (A4's closure) is expand-only.** It adds `study_group_events` and its enum type, `study_group_invites.revoked_at`, and the two indexes the group limits count through. The previous release never reads any of it and writes rows that leave the new column null, so a rollback is a deploy of the previous image; rolling back leaves the history written but unread.

**Scheduling, and the review surface's second contract (2026-12-09; the frontend's flashcards design `28-flashcards-architecture.md` §6–§7, founder delivery assignment of 2026-12-09; migration 0075).** Every recorded attempt reviews each card it covered once, at the attempt's time and in its transaction, with FSRS (Free Spaced Repetition Scheduler; Ye et al.) through `fsrs` — the reference implementation by the algorithm's authors, MIT, pure Python — at its default FSRS-6 parameters and learning steps, desired retention 0.9, fuzzing off so the same history always lands on the same date (`eulen/workspace/card_scheduling.py`). Adopted rather than hand-rolled under §8.3's dependency-first rule: the model's fitted parameters are the library's, and a second copy here would be an unreviewed reimplementation. The grade comes from what the student did and nothing else: wrong is *Again*, right but marked a guess (`confident: false`) is *Hard*, any other right answer is *Good*; *Easy* is never given. `card_schedules` holds one row per reviewed card (`state` learning/review/relearning, `step`, `stability`, `difficulty`, `due_at`, `last_reviewed_at`, `reps`, `lapses`; indexed `(user_id, due_at)`); a card without a row is **new**, and nothing was backfilled — attempts recorded before 0075 were never scheduled. Writes to a card's schedule run under a `FOR UPDATE` lock on its set's row, taken in id order, so concurrent reviews of the same cards apply one after the other. Deleting a set deletes its schedules; the account archive carries them (`card_schedules`).

What else this added, all additive and backward compatible:

- **Scope on every attempt** (`card_set_attempts.scope`: `set`, `retake`, `cards`; existing retakes backfilled as `retake`). `scope: "cards"` on the review route answers any non-empty subset of the set's cards, each once — a due review or the answered part of a session left early — with `total` the number answered; it cannot be combined with `retake_of`.
- **`confident` and `self_graded` per card** (`card_attempts`). A short-answer card may send `correct` beside its required `answer`: the stored verdict is then the student's, marked `self_graded`, so the record never passes it off as Eulen's. A multiple-choice card refuses `correct`, and a flashcard refuses `answer` (`invalid_scope`), rather than ignoring the field.
- **`Idempotency-Key` on every card write**: `POST /v1/card-sets` (the set's existing `idempotency_key`), `POST /v1/card-sets/{id}/attempts` and `POST /v1/card-reviews` (`card_set_attempts.idempotency_key`, unique per student, key and set). A repeat returns what the first request stored and schedules nothing again — a review counted twice would move each card as though it were answered twice.
- **Each set's status and source on every set response**: `card_count`, `due_count`, `new_count`, `next_due_at`, `last_reviewed_at` (one grouped query per page), and `source` — `{kind: document|library_item|message, id, thread_id}` from `card_sets.source_kind/source_id/source_thread_id`, written by generation. `GET /v1/card-sets/{id}` reads one set; the list filters by `source_kind` and `source_id` together.
- **Each card's `schedule` and `due`**, and `GET /v1/card-sets/{id}/cards?due=true` for the due cards soonest first.
- **`POST /v1/card-sets/{id}/cards/{card_id}/check`** grades one quiz answer by the attempt's own rule and records nothing, so feedback is immediate and the grading rule stays on the server; a flashcard has nothing to check.
- **The due queue across sets**: `GET /v1/card-reviews/due` interleaves due cards — sets ordered by their soonest card, one card from each in turn — with `total_due`, and `total_new`, the sum of the same sets' `new_count` (§32.134); `POST /v1/card-reviews` saves a session over cards from several sets as one `cards` attempt per set, all or nothing.
- **Generating from an answer** (`source: "message"`): an assistant message in a thread the student can read now, by the chat routes' own rule (`chat.service.readable`); anything else does not exist.
- **`card_sets` and `card_generation` in the capability matrix.** `card_sets` (writing, studying and reviewing sets) is true on every plan; `card_generation` is computed from the gate generation is admitted by — `permits` on `writer_draft`, the action it reserves — so Idle reads `false` (its free session is a chat turn, §32.110) and every paid plan `true`, and the published value cannot drift from what `reserve` enforces.

**The workspace line was numbered 0100–0104 on its branch and renumbered into the sequence when the branches were integrated (2026-10-16).** 0100 (encrypting stored reference-manager credentials) and 0101 (an export's expiry) were superseded by 0028 and 0027, which carry the same intent on the integrated schema. 0102–0104 became 0035 (`document_edit_requests`, `card_set_attempts`/`card_attempts` and `card_sets.idempotency_key`), 0036 (the `writer_draft` action, §18.5) and 0037 (`credit_ledger.unaccounted_credits`), all expand-only. **The out-of-sequence numbers were a merge-time fact, not a style choice** — five branches were in review at once and every one of them added migrations from `0024`, three of them claiming `0024` itself, so two different revisions would have been recorded as the same `alembic_version` and whichever was applied second would have been silently considered already applied, with its tables never created. A line's ids must be its own until the branches are reconciled; renumber, never reuse a neighbour's.

**Migrations 0038 and 0039 (2026-10-17).** 0038 adds `deep_research_round` to `model_purpose`, expand-only (§32.84). 0039 is the contract step 0026 deferred: it drops `council_takes.generation_id` in the same release that unmaps it, rather than one release later, because no release of the application had been deployed (founder, 2026-10-17), so no running version could still select the column. Every value it held was a random id minted for its own row and referenced nowhere, so nothing meaningful is lost; the downgrade restores the nullable column, empty, which is the shape the previous release maps.

**Migration 0018 (the exact-cost ledger) is expand-only.** It adds `ledger_lines`, the `library_indexing`, `memory_embedding` and `document_export` actions (a pinned passage's or imported reference's embeddings; a fact the student wrote or corrected in the memory panel; an export's diagrams drawn in the hosted browser — no longer written, because those diagrams render on Eulen's own diagram browser, which is not charged (§16.4.1.2), and the value stays on the type because Postgres has no `DROP VALUE`), the settlement, overrun, absorbed and retention columns on `credit_ledger`, the payment-intent and refund/dispute columns on `overage_purchases`, and `purchases_blocked_at` on `overage_balances`. The held and charged credit columns keep their physical names (`estimated_credits`, `settled_credits`) behind renamed attributes, so the previous release still reads and writes them. `credit_usd` is null on every row written before it — those actions were charged in peg-era credits, which is what null means — and no balance is converted, because a purchased credit is valued when it is consumed (§18.3).

---

## 31. Consolidated Decision Log

Every architectural decision this document makes or carries, in one place. **Basis** distinguishes what was decided upstream from what is settled here.

| # | Decision | Outcome | Basis |
|---|---|---|---|
| 1 | Backend language & framework | Python 3.13 + FastAPI | DECIDED §4.13 |
| 2 | Deployment shape | Modular monolith; 3 process roles + separate ingestion image | ARCHITECTURE §32.1 |
| 3 | Primary database | Managed Postgres + pgvector, single store; **standard Postgres only, portable off Supabase** | DECIDED §4.4.3 / ARCHITECTURE §32.20, §32.67 (single store revisitable on proven benefit by Founder decision, §32.20) |
| 4 | DB access layer | SQLAlchemy 2.x async + Alembic; no Supabase client/PostgREST | ARCHITECTURE §32.3 |
| 5 | Authorization boundary | Application code, not RLS | ARCHITECTURE §32.21 |
| 6 | Identity provider | OIDC/JWT behind an internal interface; Supabase Auth at launch; `users.id` is Eulen-owned | ARCHITECTURE §32.4, §32.67 |
| 7 | Object storage | S3-compatible; Cloudflare R2; **private**, presigned reads; content-addressed | DECIDED §4.7.6 / ARCHITECTURE §32.5, §32.22 |
| 8 | Redis | Railway service on the private network (was Upstash); queues, buckets, admission control, streams, cache | ARCHITECTURE §32.6 |
| 9 | Background jobs | ARQ (asyncio-native) | ARCHITECTURE §32.7 |
| 10 | Scheduling | Postgres-backed durable schedule + dispatcher; never cron | ARCHITECTURE §32.8 |
| 11 | Inference provider/model | DeepSeek serving `deepseek-flash`; every other model through the gateway; identifiers are configuration | DECIDED — founder, 2026-11-07 (§32.103) |
| 12 | Inference client | `openai` SDK + Eulen-owned serialization layer implementing DeepSeek's wire contract | ARCHITECTURE §32.9 |
| 13 | Context ceiling & budgeting | 256K, one shared budget, three structural regions, priority truncation, safety never evictable; **emission ordered by cache property — every block that changes from one turn to the next goes behind the history, the turn's instant included** | DECIDED §4.2.3 / ARCHITECTURE §32.29, §32.93 |
| 14 | Prefix-cache discipline | Auxiliary calls append, never prepend; Council roles as trailing messages | ARCHITECTURE §32.32 |
| 15 | Compaction | Merge, never copy-forward | ARCHITECTURE §32.31 |
| 16 | Reasoning temperature | The served model's own levels, each sent under its own name with no aliasing — today `none`/`low`/`high`/`max`, default `high`, `low` for internal calls; per-user default, structurally decoupled from tools; Idle gets every level but the most intensive. Earlier: a Low/Medium/High dial mapped one step above its namesakes (`medium`/`high`/`max`, `none` never sent; 2026-08-25), superseded 2026-11-07 (§9.5, §32.103); its default `MEDIUM` → wire `high` was confirmed on 504 measured turns, and no rung separated on quality (2026-09-20) | DECIDED §4.2.4, founder 2026-08-25, 2026-09-20 and 2026-11-07 / ARCHITECTURE §32.33, §32.34, §32.103 / EVIDENCE `eval/thinking/` |
| 17 | Structured output | JSON-object mode with the schema inlined, `json-repair`, Pydantic validation; no `json_schema` request (the route refuses it) | ARCHITECTURE §32.10, founder 2026-12-15 |
| 18 | Prompt optimization | `dspy` offline only, frozen artifact, never on the request path | ARCHITECTURE §32.35 |
| 19 | Model-visible content | Mandatory `Model Experience` block, lint-enforced | ARCHITECTURE §32.36 |
| 20 | Routing layer | One structured call per turn carrying both grounding and deep-research thresholds | DECIDED §4.4.2 / DERIVED |
| 21 | Silo implementation | One index, metadata predicates + scope boost — not three physical indexes | ARCHITECTURE §32.39 |
| 22 | Chunk schema | `(document_id, page, bbox)` mandatory on every chunk | ARCHITECTURE §32.38 |
| 23 | Citation enforcement | In-code verbatim substring + page-span verification before the student sees it | ARCHITECTURE §32.38 |
| 24 | Capability states | Five-state vocabulary; `error` never presented as `empty` | ARCHITECTURE §32.44 |
| 25 | Ingestion branch | Born-digital vs. scanned before any OCR spend | ARCHITECTURE §32.37 |
| 26 | Ingestion quality gates | Per-page confidence (with published precision/recall), repetition detection, script check; flag rather than delete | ARCHITECTURE §32.37 |
| 27 | Parser & OCR engine | Docling structural; **Azure AI Document Intelligence** the OCR engine (gate run 2026-09-30); `opendataloader-pdf` must earn a JVM | ARCHITECTURE §32.12, §10.3.4 |
| 28 | Reference extraction | Grobid, scholarly input only | ARCHITECTURE §32.13 |
| 29 | Retrieval evaluation | **Ships.** Two tiers: deterministic zero-inference gating merges, LLM-judge nightly gating releases; per-language | DECIDED founder 2026-08-21 / ARCHITECTURE §32.45 |
| 30 | ~~Elicit usage~~ — superseded, Elicit removed 2026-09-18 | A vendor's synthesis endpoints are never called, whatever the vendor — the ruling that outlived it | ARCHITECTURE §32.41 |
| 31 | Firecrawl | Hosted API only; self-hosting excluded on AGPL grounds | ARCHITECTURE §32.42 |
| 32 | Web search | **DeepSeek's Search API, then Brave, then Tavily**, one interface | ARCHITECTURE §32.11 |
| 33 | Fetch ladder | `curl-cffi` → Firecrawl → browser; no LLM-driven browsing | ARCHITECTURE §32.43 |
| 34 | Extraction pipeline | fetch → anti-bot gate → sanitize → `trafilatura` → chunk | EVIDENCE synthesis §2.4, §2.5 |
| 35 | Scraped cache | Shared, content-scoped, freshness via Firecrawl `changeTracking` | DECIDED §4.10.2 |
| 36 | Academic sources | Free/open-access only at MVP; **OpenAlex added**; JSTOR excluded outright; Semantic Scholar and CORE built as best-effort enrichment, off until named (2026-10-01) | DECIDED blueprint §12.7 / EVIDENCE §10.7.1 |
| 37 | Credibility | DOAJ positive signal, Crossref/Retraction Watch exclusion, citation/recency re-ranking | DECIDED blueprint §12.7 / ARCHITECTURE §32.40 |
| 38 | Memory layer | Structured-primary, vector-secondary, on Postgres; bespoke, no framework | DECIDED memory arch |
| 39 | Memory on context change | **Each fact records the university and major it depends on; whether it applies is computed from the profile at read time. A change writes nothing; changing back restores; nothing is deleted, superseded or blended.** Resolved 2026-09-29 | ARCHITECTURE §32.46 |
| 40 | Memory write path | Security boundary; external content never a memory candidate | DECIDED memory arch §2.7 |
| 41 | Deep Research stop condition | Statistical (`0.4·coverage + 0.3·consistency + 0.3·saturation`), calibrated per language; hard batch and credit ceilings; every sub-question looked into first | ARCHITECTURE §32.47, §32.121 |
| 42 | Council | 4 takes + cross-review + synthesis; Max-only; own reasoning dial; same credit pool | DECIDED blueprint §7.6 |
| 43 | Agent tasks | Three shapes; durable event-sourced scheduler with the five stated semantics | DECIDED blueprint §7.4 / ARCHITECTURE §32.8 |
| 44 | Monitoring failure state | `changeTracking` primary + adaptive relocation, scoped to monitoring only; never "nothing new" on a broken selector | ARCHITECTURE §32.48 |
| 45 | Tool-loop guards | Repeat-tool-reminder, per-tool timeouts, hidden search budgets with round-robin merge | ARCHITECTURE §32.49 |
| 46 | Skills | Eulen-owned library in code, every plan has all; one per category from every source; the student and the model both choose; structurally privilege-capped | DECIDED founder 2026-11-12 / ARCHITECTURE §32.112 |
| 47 | Skill review surface | Withdrawn with the community library | ARCHITECTURE §32.52, superseded by §32.112 |
| 48 | Writer storage | Structured JSON document model + append-only revisions; assistant edits attributable and reversible | ARCHITECTURE §32.54 |
| 49 | Export | Full parity every tier; `python-docx`/`openpyxl`/`python-pptx`/WeasyPrint; Arabic shaping is an acceptance test | DECIDED blueprint §13.3 / ARCHITECTURE §32.18 |
| 50 | Reference-manager import | Zotero + Mendeley via OAuth API; EndNote via file import | DECIDED blueprint §4.2 / ARCHITECTURE §32.53 |
| 51 | Study groups | Max creates (decided as "Pro", the top plan before 2026-11-11); **Plus/Pro/Max join, Idle excluded**; invite-only; per-participant usage attribution, no pooling | DECIDED founder 2026-08-21 (tiers, invite); attribution and permissions RATIFIED, A4, 2026-09-29 / ARCHITECTURE §32.55 |
| 52 | Dashboard | No payload at all for Idle; live usage widget, rolled-up everything else | DECIDED §4.9.2 / ARCHITECTURE §32.23 |
| 53 | Streak | Consecutive days with a substantive interaction (a message answered, a card review saved or three pages read, §32.135, §32.142), computed in the student's local day; no break notification | DECIDED blueprint §9.7 |
| 54 | Weekly recap | Fixed weekly cadence; no recap generated for an empty week; full content never share-gated | DECIDED blueprint §11.4 |
| 55 | Notifications | Closed category enum; in-app SSE + email at MVP; transport-agnostic model | DECIDED blueprint §9.6 / ARCHITECTURE §32.56 |
| 56 | Usage enforcement | Two continuous token buckets, most-restrictive-wins, atomic Lua; overage as a third non-time ledger | DECIDED §4.8 / usage-limit research §1.4 |
| 57 | Credit values | Plus 124/405, Pro 281/914, Max 422/1,374 (general, 5h/5d); web search 14/48, 28/97, 54/181; Idle one free session (§32.110); 1 credit = $0.001. Worst case 62% (Plus, Pro) and 49% (Max) of the plan's lowest monthly revenue | DECIDED §4.8.1, founder 2026-09-27, 2026-11-08, 2026-11-10, 2026-11-11, 2026-12-15 / §18.1, §32.107, §32.109, §32.110 |
| 58 | Reserve-then-settle | Reservation before work; settlement against provider `usage`; divergence monitored | DERIVED / ARCHITECTURE §32.65 |
| 59 | Auxiliary model calls | **Billed to the triggering turn**, charged exactly per call; the additive `w_aux` is superseded | DECIDED founder 2026-08-21, 2026-09-27 / §32.68, §32.75 |
| 60 | Overage | 1.4× markup; offered only at the moment of block | DECIDED unit economics §10.2 |
| 61 | Billing | Stripe sole processor; annual + monthly, annual default; verify → persist raw → 200 → dispatch | DECIDED §4.9.4 / DERIVED |
| 62 | Downgrade | Paused and resumable; dormancy computed, never materialised destructively | DECIDED blueprint §10.8 / ARCHITECTURE §32.58 |
| 63 | Institutional | Sales-assisted only; hashed single-use keys; annual seat at one tier; 10/20/30/35–40% discounts; one admin | DECIDED §4.9.3 |
| 64 | Saturation | Priority admission control with aging; genuine queued state; **no ETA, ever** | DECIDED §4.14 / ARCHITECTURE §32.59 |
| 65 | Retrieval-side security | One choke point: SSRF guard with DNS-rebinding hardening, anti-bot gate, hidden-content sanitisation, credential scrubbing | ARCHITECTURE §32.60 |
| 66 | Fetch posture | **`robots.txt` not consulted**; identification, per-host throttling, `429`/`Retry-After` and auth boundaries stand | DECIDED founder 2026-08-21 / ARCHITECTURE §32.61 |
| 67 | Bilingual standard | English and MSA equal; four testable backend obligations | DECIDED blueprint §12.6 |
| 68 | Analytics | Tinybird for Eulen's own; signed one-way feed to Track A; PostHog not adopted | DECIDED §4.4.3 / ARCHITECTURE §32.62 |
| 69 | Track A feed | Durable outbox, `event_id` reused on retry, written in the causing transaction | ARCHITECTURE §32.63 |
| 70 | Reconciliation counterpart | `GET /internal/v1/events`, signed, returning outbox envelopes verbatim | ARCHITECTURE §32.64 |
| 71 | Cost ledger | Every model call recorded with `purpose` and real dollars; Postgres + Tinybird, reconciled nightly | ARCHITECTURE §32.65 |
| 72 | Retention | Indefinite; no purge job; distinct deletion semantics per object (§4.6). A Library item's removal hides and keeps, an identical re-upload restores it free, and physical erasure is an audited operator act for legitimate deletion requests only | DECIDED §4.17; founder 2026-10-16 |
| 73 | Toolchain | uv, ruff, mypy --strict, pytest, pre-commit, GitHub Actions | ARCHITECTURE §32.2, §32.19 |
| 74 | Deployment | Railway; api/worker/scheduler always-on, ingest run-and-release | DECIDED §4.4.3 / ARCHITECTURE §32.1 |
| 75 | Configuration | One typed settings module; production refuses to boot without required secrets; provider-agnostic names | ARCHITECTURE §32.66 |
| 76 | Migrations | Expand-migrate-contract; no down-migration required for rollback | §30.4 |
| 77 | Licensing | Five-item register; PyMuPDF/MinerU/llama-parse excluded; Surya weights flagged; Firecrawl hosted-only | EVIDENCE synthesis §2.8 |
| 78 | Credit pools | **Two pools.** General (text/attachments/Council/Deep Research) + a separate web-search quota; two budget bars | DECIDED §4.8.4 + blueprint §10.4, reaffirmed founder 2026-08-21 / §18.2 |
| 79 | Platform-borne cost | Complete register of model cost Aimware absorbs, by group, with COGS-ceiling coverage stated | §18.9 |
| 80 | Attachment allowlist | Day-one set incl. handwritten notes, audio, code, `.bib`/`.ris`; **video excluded**; per-file caps only | DECIDED founder 2026-08-21 / §7.6 |
| 81 | Alternate modalities | **Diagrams as validated code**, rendered client-side; audio summaries out of MVP scope | DECIDED founder 2026-08-21 / ARCHITECTURE §32.70 |
| 82 | Account data export | **Platform-side only**, internal, audited before execution, 7-day artifact retention; no user-facing archive | DECIDED founder 2026-08-21 / ARCHITECTURE §32.69 |
| 83 | Arabic academic sources | DOAJ + OpenAlex language filters verified live; **Eulen resolves language locally and never drops a work for it** (amended 2026-09-30, §10.7.1); Arabic questions use the language-agnostic plan of §10.7.3; specialist indexes remain licensed-only | DECIDED founder 2026-08-21 / EVIDENCE §10.7.1; amended DECIDED 2026-09-30 / EVIDENCE §10.7.3 |
| 84 | Platform portability | No exclusive vendor; standard Postgres only, identity behind an interface, provider-agnostic connection strings | DECIDED founder 2026-08-21 / ARCHITECTURE §32.67 |
| 85 | Source-priority hierarchy | Ranked sources, book library highest, fall through on absence; no source is a blocker or a failure | DECIDED founder 2026-08-21 / ARCHITECTURE §32.71 |
| 86 | Cost attribution rule | Work serving a user's request — memory included — belongs to that user's buckets, never platform-cost | DECIDED founder 2026-08-21 / §18.9 |
| 87 | The credit | **Fixed at $0.001 of cost**; every action charged its exact catalogued cost; holds refunded to it; windows sized to a 50%-of-price worst case | DECIDED founder 2026-09-27 / §18.1, §18.3, §32.75 |
| 88 | Overage reversals | Grants net of the payment fee; refunds claw back proportionally; a lost dispute blocks purchases | DECIDED founder 2026-09-27 / §18.7 |
| 89 | Company-borne cost protection | Every paid dependency catalogued in its own billing unit; billed reads held step by step; a daily spend fuse per billing account; signed upload lengths | DECIDED 2026-09-27 / §18.11, §32.76 |
| 90 | Storage allowance | 5 GB of uploads per account, across chat and Library, counted once per distinct file and not once it is removed from the Library; the same on every plan; never an upgrade prompt | DECIDED founder 2026-09-28, removed files 2026-12-25 / §18.11, §32.148 |
| 91 | Firecrawl's catalogued price | The extra-credit rate of the verified plan; until verified, Hobby's $5.00 per 1,000, the highest of any self-serve plan | DECIDED 2026-09-28 / §18.11 |
| 92 | Memory ceiling | Enforced at the one write, under the student's lock. A student's own entry is **refused** (`409 memory_full`); Eulen's inference makes room only from facts the system wrote and the student never touched, else learns nothing. Size bounded too | ARCHITECTURE §32.77 / §11.5 |
| 93 | Retrieval-side fetch boundary | One boundary for every fetch: monitoring reads down the ladder; a response is a page only with a success status and a markup body (PDFs go to the parser); a removal expires; the sanitiser reads declarations; each rung's network promise is enforced | DECIDED founder 2026-10-10 / ARCHITECTURE §32.80 |
| 94 | Integrity gate and sanitiser shield | The gate reads volume of prose before density (the 1% floor applies only under 1,000 characters); a page whose `hidden`/`visibility:hidden` masks hold half of its text is kept | DECIDED founder 2026-10-10 / ARCHITECTURE §32.81 |
| 95 | The free retrieval path | Pages are read for recall before they are called empty; the escalation signal is the outcome; bodies are decoded as a browser decodes them; text PDFs are read locally; the pages of a search are read together under a deadline | DECIDED founder 2026-10-10 / ARCHITECTURE §32.82 |
| 96 | Purpose enum admission | §9.4's enum stays closed and admits a member only by rule: a distinct request-path call that existing members misclassify, expand-only, relabelled not repriced, recorded first. `deep_research_round` is the first admitted | DECIDED founder 2026-10-17 / ARCHITECTURE §32.84 |
| 97 | Account emails | The identity provider sends no mail: every account email reaches the backend's send-email hook (Standard Webhooks, verified, replay-guarded), which renders designed HTML plus plain text in the student's language and sends it through Resend; failures fail the student's request; notification email shares the same design since D22 (§32.116) | DECIDED founder 2026-11-23 (D20) / ARCHITECTURE §32.115 |
| 98 | Magic-link sign-in | Kept enabled and supported: the send-email hook's sign-in-link message is intended product behaviour, not a side effect of GoTrue's defaults | DECIDED founder 2026-11-28 (D21) / ARCHITECTURE §32.115 |
| 99 | Notification email design | Notification emails (usage, billing and the rest, §17.4) use the account emails' design: one layout, designed HTML plus a plain-text part with the same words, in the student's saved language, the button leading to the configured client — implemented 2026-12-03 | DECIDED founder 2026-11-28 (D22) / ARCHITECTURE §22.1, §32.116 |
| 100 | Email language | The language saved from sign-up governs every email the backend sends until the student changes their preference | DECIDED founder 2026-11-28 (D23) / ARCHITECTURE §32.115 |
| 101 | Account email go-live | Committed sequence: backend first with its four settings, verified ready; then the identity service's hook variables; then the obsolete `GOTRUE_SMTP_*` removed. Real delivery is enabled only after three mandatory acceptance tests pass (rendering in Gmail, Outlook and Apple Mail; real delivery through Resend; link tracking off, links not rewritten, one-time tokens not exposed) — not run yet | DECIDED founder 2026-11-28 (D24) / ARCHITECTURE §32.115, OPERATIONS |
| 102 | Interface sound preference | Stored per account as `users.sounds_enabled`, **on by default**; set through `PATCH /v1/me/preferences` and returned on `GET /v1/me` on every plan, with no tier gate; the client applies it and the server never plays sound | DECIDED founder 2026-11-21 (D4) / ARCHITECTURE §26.2 |
| 103 | In-app reduce-motion preference | Stored per account as `users.reduce_motion`, **off by default**, where off means "follow the device"; set through `PATCH /v1/me/preferences` and returned on `GET /v1/me` on every plan, with no tier gate; the client reduces motion when it is on or the device asks, and the server never acts on it | DECIDED founder 2026-11-21 (D10) / ARCHITECTURE §26.2 |
| 104 | Announcement dismissals | A student's dismissal of an announcement is stored per account (`announcement_dismissals`, keyed by account and the announcement's stable id), so it holds on every device and in every session, indefinitely; the backend decides what is shown and what is dismissed, and the client stores nothing. Writes are idempotent; the records are in the account export and are deleted with the account. Operators publish and withdraw announcements, in both languages, on the administrative surface | DECIDED founder 2026-12-03 (D28) / ARCHITECTURE §26.2 |
| 105 | Notification email unsubscribe | Every notification email carries `List-Unsubscribe` (https) and `List-Unsubscribe-Post: List-Unsubscribe=One-Click`, per category, and a footer link; a signed, single-purpose, year-long token turns that category's email off; `GET` never unsubscribes; account emails carry neither | DECIDED lead under founder delegation 2026-12-03 / ARCHITECTURE §32.117 |
| 106 | Profile pictures and presence | A student's picture — their upload, else the picture their identity provider supplied, else initials from their name — and their presence (online, away, busy, offline) are shown to the people who share a live study group with them, and to nobody else. Pictures are decoded and re-encoded into fixed WebP sizes, served through the API with the bearer token, and deleted with the account; the provider's picture is fetched by the backend through the SSRF guard, never linked. Presence is computed from session leases, activity and a mode the student chooses (automatic, busy, invisible) and delivered by a resumable per-viewer stream | ARCHITECTURE 2026-12-03 under the founders' instruction; the invisible mode and the visibility rule are recorded for founder review / §16.6 |
| 107 | Usage `near` | Every budget `GET /v1/usage` and the stream's `budget` event disclose carries `near`: true when `0 < fraction_remaining <= usage_near_fraction_remaining` (default 0.25, strictly between 0 and 1); false on an empty pool, which is exhaustion, not nearness | DECIDED lead under founder delegation 2026-12-06 / ARCHITECTURE §32.118 |
| 108 | Password change reauthentication | A password change (`PUT /user` with a `password`) from a session the identity provider created more than 24 hours ago needs the one-time code `GET /reauthenticate` emails (`GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION=true`; GoTrue's own rule, `session.CreatedAt` + 24 h, which a token refresh does not renew). The client asks for the code exactly when GoTrue answers `400 reauthentication_needed`; the backend's send-email hook sends it as the `reauthentication` message; the entrypoint refuses to start without the setting | DECIDED founder 2026-12-07 / `vendors/supabase_auth/config/auth.env.example` |
| 109 | Export failure codes | An export's `error_reason` and the export routes' `422 invalid_scope` `details.reason` carry a closed set of stable codes — `subject_not_found`, `not_exportable`, `layout_invalid`, `render_failed` — which the client words; the English detail is logged, never returned. Migration 0071 converted stored English | DECIDED founder 2026-12-07 / ARCHITECTURE §16.4 |
| 110 | Council's place | A mode of Chat, as Deep Research is: asked in a thread, shown there as an activity trail, answered there as a message; the separate surface, its start route and its session list are retired, and every past session was given a thread of its own | DECIDED — founder, 2026-12-15 (§13.1, §32.125) |
| 111 | The backend review's thirteen questions | Uploads limited apart from other actions (ten at once); a removed Library file stops counting; a device is asked after three accounts in a day and refused after fifty; only a newer token changes the address; a question may reach all five sources, and is also searched in English; slide notes read, comments not; a sync that could not be saved says so; long messages searched for by their subject; paid tests started by hand, everything else on every merge | DECIDED founder 2026-12-25 / §32.148 |
| 112 | Consent | The Terms, the Privacy Policy, processing outside the Kingdom and being 18 or over, accepted once per version after any sign-up and recorded; until then an account reads, exports, cancels and deletes, and changes nothing | DECIDED founders 2026-12-25 / §5.7, §32.149 |

---

## 32. Decision Records

Each record states the decision, the constraint that determines it, the alternatives ruled out, and the sections it governs. All carry equal authority relative to each other; all are subordinate to any founder decision, including one taken after the record was written, which supersedes it immediately and without the record needing to be edited first (precedence rule, rule 5).

### 32.1 Deployment shape — modular monolith, three process roles, separate ingestion image
**Decision.** One codebase, three always-on process roles (`api`, `worker`, `scheduler`) plus a run-and-release `ingest` image.
**Constraint.** Eleven functional areas share a domain model densely (a turn touches entitlement, retrieval, memory, metering and analytics), and the team is small. Ingestion is the one workload whose resource profile, dependency weight and latency requirements differ in kind.
**Ruled out.** Independent services per functional area — multiplies failure modes and deployment surface for no scaling need §20.4 identifies. A single always-on process including ingestion — pays for idle heavy compute between scanning batches, the exact utilization mistake §4.2.1's managed-provider decision exists to avoid.
**Governs.** §2.1, §30.1.

### 32.2 Toolchain and runtime
**Decision.** Python 3.13, `uv`, `ruff`, `mypy --strict`, `pre-commit`, GitHub Actions.
**Constraint.** `AIMWARE_CONCEPT.md` §4.13 sets a "production-grade, dependency-first standard, deliberately excluding manual sloppy work" as an explicit founder quality bar. Track A already runs this exact toolchain, so a second convention would be gratuitous divergence. Python 3.14 is not taken because ingestion-side native wheels are not uniformly available and the ingestion image must share the API image's interpreter to keep one lockfile.
**Ruled out.** Poetry/pip-tools (slower, and `uv` is ecosystem-coherent with `ruff`); non-strict mypy (a type checker that permits `Any` at boundaries does not catch the class of bug it exists for).
**Governs.** §3, §29.1.

### 32.3 SQLAlchemy async + Alembic; no Supabase client
**Decision.** All database access goes through the application's own typed models over a direct Postgres connection.
**Constraint.** Supabase's client libraries and PostgREST surface are designed for clients talking directly to the database; this backend is the trust boundary and needs typed models, transactions spanning several tables, and migrations under version control.
**Ruled out.** `supabase-py` for data access — it would put a second, untyped access path beside the primary one, and make transactional invariants (the outbox written in its causing transaction, §23.3) impossible to express.
**Governs.** §3, §4.1.

### 32.4 Identity behind an interface; Supabase Auth as the launch implementation
**Decision.** Authentication sits behind an internal `IdentityProvider` interface verifying OIDC/JWT against a JWKS endpoint. Supabase Auth implements it at launch.
**Amended 2026-10-07.** It is run self-hosted rather than as a Supabase project, chosen over Keycloak and Logto OSS by a practical comparison against this interface's own verifier (25 of 25 contract checks against 21 and 23; `eval/identity_bakeoff/report.md`). Signing keys and Apple's client secret rotate automatically inside the service, and the backend watches what it publishes (`OPERATIONS.md` §7, *Identity: self-hosted Supabase Auth*). The decision above is unchanged: the interface, not the vendor, is what the domain model sees.
**Constraint.** §4.6.1 requires email/password plus Google and Facebook OAuth, and §4.15 requires an email-verification gate — all provided natively by infrastructure already committed. A self-built version would be a second credential surface to defend forever. But §32.67's portability requirement means the provider cannot be allowed to reach into the domain model.
**Ruled out.** Hand-rolled auth (the surface Track A deliberately avoided for the same reason); Auth0/Clerk (a new vendor and per-MAU cost for capability already present); **binding `users.id` to the provider's subject** (convenient, and it is precisely what makes an identity provider unswappable).
**Residual cost, stated.** Migrating providers still requires either a password-hash export or a reset flow for credentialed accounts. The interface removes the schema-wide cost, not that one.
**Governs.** §5.2, §5.3, §6.1, §6.2.

### 32.5 Object storage — Cloudflare R2, private, presigned reads
**Decision.** R2, private buckets, short-lived presigned URLs.
**Constraint.** §4.7.6 decides S3-compatible storage but names no provider. R2 speaks the S3 API, so `boto3` is unchanged and the provider stays endpoint-plus-credentials. Access policy is the inverse of Track A's public-read: Eulen's objects are a student's own coursework, and a durable public URL would make private material permanently reachable.
**Ruled out.** Public-read (correct for Track A's anonymous-audience marketing media, wrong for student content); long-lived signed URLs (a leaked link becomes a durable one).
**Governs.** §3, §4.3.

### 32.6 Redis provider and roles
**Decision (amended 2026-10-06).** One Redis instance, run as a Railway service beside Postgres on the private network and encrypted in transit by it, serving queues, token buckets, admission control, generation streams and cache. The launch choice was Upstash over TLS; it is dropped because every streamed token is two commands (§7.5) — about $0.021 a turn on pay-as-you-go against $0.0011 of inference, and a hard 10,000 commands a second — and because the suite runs `redis:8`, which the Railway service is. The rationale, the comparison and the runbook are `OPERATIONS.md` §7, *Redis: Railway's own instance*.
**Constraint.** The metering layer (§18.4) is untestable without a real Redis, and it must be exercisable from a developer machine and CI, not only from a deployed platform project. Upstash speaks the standard wire protocol, so provider choice is purely a connection string — the same reasoning §32.5 applies to object storage.
**Ruled out.** A platform-bound managed add-on (cannot be reached before the platform project exists); a second stateful service for caching (reusing the required instance keeps the infrastructure footprint unchanged).
**Governs.** §3, §4.4, §6.4, §30.2.

### 32.7 ARQ for background jobs
**Decision.** ARQ, asyncio-native, Redis-backed.
**Constraint.** Eulen's job workload is overwhelmingly I/O-bound async — provider calls, HTTP fetches, database round-trips. A Deep Research run holds many concurrent outbound calls for minutes; an asyncio worker handles hundreds of such jobs per process. Jobs also call the same async services the API calls, so a sync worker would need a parallel sync path or thread-pool bridging everywhere.
**Ruled out.** Celery — prefork-first and sync-first; would need a process per concurrent long-running job and an awkward async bridge, and its scheduler (Beat) is the wrong shape for per-user timezone-aware schedules (§32.8). Temporal — a whole additional stateful service and operational model for durability §14.2's own table already provides. The job interface is a thin internal module, so this is reversible.
**Governs.** §3, §24.2.

### 32.8 Scheduling — durable Postgres table, never cron
**Decision.** Due work lives in Postgres with `next_run_at`; a dispatcher claims rows with `FOR UPDATE SKIP LOCKED`. Platform maintenance uses the same table.
**Constraint.** Per-student schedules with explicit timezones are *data*: a student creates, edits, pauses and cancels them at runtime. Cron and deployment-level periodic schedulers cannot express that, cannot be edited by a user, and cannot carry the semantics §14.2 requires (minimum interval, DST gap rejection, per-instant idempotency, non-inheritance across forks).
**Ruled out.** Celery Beat / cron entries (schedules become deployment configuration); a third-party scheduling service (new vendor for a table and a loop).
**Governs.** §14.2, §24.4.

### 32.9 Inference client — thin Eulen-owned layer over `openai`
**Decision.** The `openai` SDK pointed at the provider (DeepSeek for chat, the gateway for every other model since §32.103), wrapped by an Eulen-owned serialization layer implementing §9.3's wire contract.
**Constraint.** There is no first-party DeepSeek Python chat SDK, so no library implements DeepSeek's own rules — the `null`-content session-bricking bug, `reasoning_content` round-tripping, `include_usage`, effort vocabulary, purpose tagging. These are Eulen's responsibility whichever client is used.
**Ruled out.** `litellm` as the *only* layer — provider abstraction is useful, but the wire-contract details must not be silently lost inside an abstraction; if `litellm` is added later for fallback routing, this serialization layer stays underneath it.
**Governs.** §3, §9.2, §9.3.

### 32.10 Structured output — JSON-object mode, the schema inlined, validated locally
**Decision. [DECIDED — founder, 2026-12-15]** Every structured call asks for a JSON object, carries the response model's JSON Schema in one trailing user message, repairs the reply with `json-repair` and validates it with Pydantic; one retry follows an answer that did not validate (`inference/structured.py`).
**Constraint.** Four core subsystems depend on reliable structured output from a model that cannot be fine-tuned. The served route documents only `text` and `json_object` and refuses `json_schema` with `400` on every call (`eval/reservations/AUDIT.md` R18), so a `json_schema` request is a round trip that cannot succeed.
**Ruled out.** `json_schema` requests (refused by the route); a structured-output library (its mode selection would only ever choose JSON-object mode here, and its JSON mode rewrites the system message, which §32.32 forbids); `outlines`/`guidance` (require logit access a managed provider does not expose).
**Governs.** §3, §9.6.

### 32.11 Web-search provider — the chat provider's Search API, then Brave, then Tavily, one interface
**Decision. [DECIDED — founder, 2026-12-15]** Discovery asks three providers behind one `WebSearch` protocol, in a fixed order, and stops at the first that returns results: **DeepSeek's Search API**, then **Brave**, then **Tavily**. A provider that is paced out, failing or empty hands the search to the next (`websearch.WebSearchSource`). Each is asked where it is configured (`AppSettings.web_search_providers`): DeepSeek's wherever the chat route is DeepSeek's, over `INFERENCE_API_KEY`; Brave over `WEB_SEARCH_API_KEY`; Tavily over `WEB_SEARCH_FALLBACK_API_KEY`.
**Why DeepSeek's Search API first.** It answers over the credential and account the chat route already holds, so it adds no vendor, no key and no third party: the student's queries go to the provider that already serves their conversation. It bills **$0.75 per 1,000 searches that return results and nothing for an empty or failed one**, against Brave's $5 and Tavily's $8 per 1,000 billed whatever they return, and it allows 100 searches a second (`eval/launch/deepseek_api_contract.json`). Its spend is the chat account's and counts against that account's fuse (§18.9). Only URLs and titles are taken from it, as from the others: its summaries and page content are never requested, because page text reaches the model only through §21.4's choke point after the fetch ladder reads it from its origin. Its only language control is the strict `lang:` filter, so it is sent no language (a preference, never a filter, §10.9), and `localization`, which takes an IP address, is never sent.
**Why Brave before Tavily.** The bilingual measurement (§33.1 item 7): 400 discovery calls over 50 Arabic and 50 English Jordanian-curriculum queries, both providers, paired per query (`eval/launch/websearch_provider.json`, raw evidence at `eval/websearch/raw-v1.jsonl`). Arabic `rung_yield` saturated at 0.92–1.00 for both, so the pre-registered primary metric did not separate them; the third pre-registered tie-break did — **Arabic discovery p95 of 728 ms for Brave against 4,531 ms for Tavily** — on a rung that is last in a descent sharing one 8-second budget. `reachable_at_3` corroborates at +0.580 [+0.340, +0.820] in Arabic. Brave matches or beats Tavily on every English metric, so §22.1's Arabic veto never fires. Tavily cleared every correctness bar, with zero discovery errors in 200 calls, and is kept as the last fallback under §10.1.1's no-single-point-of-failure posture.
**Ruled out.** Bing's classic API (retired, HTTP 410) and its agent-shaped replacement; SerpApi (undisclosed latency, hourly limits); Exa (no disclosed standard-tier latency); DeepSeek's server-side web tools, which run the search inside the model call and return provider-written text that would bypass §21.4.
**Legal and commercial compatibility.** Brave and Tavily were read through their live terms and are **compatible** (`eval/launch/websearch_provider.json` → `legal_commercial_compatibility`).
- **Attribution is optional.** Brave Search API Terms (1 Sep 2026) §3(d): *"Customer **may** provide attribution."* Eulen does not elect it, so nothing is shown to students.
- **§10.10's cross-user cache is permitted under the strictest line, Brave's.** §2(b)(i) bars storing or building a database of *Search Results*; §9(d) puts the linked page in the publisher's hands. `web_cache` holds page text Eulen fetched from the origin, keyed by a URL hash; no query-to-results mapping is persisted (`retrieval_events` carries counts and states, never URLs); the title and the snippet are discarded at the boundary. Because any of the three providers may answer a given search, all three are held to this line (`websearch.py`), and `web_cache_ttl_hours` is a licensing setting as well as a cost one.
- **Search Results never become training or evaluation data** (Brave §2(b)(xiii)).
- **Tavily's performance figures are internal.** Tavily Platform Terms (4 May 2026) §3.2(x) forbids disclosing performance information about its Services; the Tavily figures here and in `OPERATIONS.md` must not be published externally.
- **Retention.** Brave keeps query logs ≤90 days and trains on nothing; Tavily's §9.2/§6.5 permit retaining Customer Input and training on it; DeepSeek already receives the conversation the query is drawn from. `users.web_search_enabled` defaults to **false**, so no query reaches any provider without the student's opt-in.
**Eulen's own ceiling on discovery calls.** Each provider's rate is its row in `pacing.POLICIES` — DeepSeek 10/s (a tenth of its published 100), Brave 5/s (a tenth of its 50), Tavily 1/s (§21.4's norm for a vendor that publishes no per-second figure) — enforced fleet-wide by the Redis token bucket §21.4's per-host throttle uses, and checked **before** anything is held: a provider Eulen paced itself out of is skipped for the next, and only when all are is the rung `not_checked` with `rate_limited`, costing the student nothing.
**Governs.** §3, §10.9.

### 32.12 Document parser — Docling structural, Azure the OCR engine
**Decision.** Docling (MIT) as the structural parser, called directly as a Python library; `opendataloader-pdf` is a challenger that must earn a JVM.
**Outcome, 2026-09-30.** The Arabic acceptance gate ran (§33.1 item 1; `eval/ocr/README.md`) and selected **Azure AI Document Intelligence** (`prebuilt-layout`) as the OCR engine. Docling remains the structural parser; the two are different stages of the same pipeline, and the engine-agnostic `DocumentParser` protocol meant the outcome changed a settings value and a dependency rather than the pipeline.
**Constraint.** `opendataloader-pdf`'s own published benchmark rates Docling above its local mode overall (0.882 vs 0.831) and dramatically on tables (0.887 vs 0.489), and its own best score is achieved by calling Docling. It has no daemon mode, so every conversion spawns a JVM — against its own experiment log showing a resident worker is 3.3× faster.
**Ruled out.** Adopting the JVM orchestration layer on benchmark ordering alone (the benchmark is vendor-published; the ordering is a hypothesis).
**Carried forward regardless of engine.** The bounding-box-on-every-element output contract (§10.4), the hidden-content filters (§21.4), and the triage-with-published-precision discipline (§10.3.3) are adopted as requirements independent of which engine wins.
**Gated by.** The Arabic acceptance bake-off, which has run (§33.1 item 1; `eval/ocr/README.md`) and selected Azure AI Document Intelligence as the OCR engine.
**Re-tested 2026-12-15 against the chat provider's OCR API** (`deepseek-ocr`, on the same 120-case set, CI run 49639561188): Arabic text fidelity 0.704 typeset and 0.520 handwritten against Azure's 0.929 and 0.848, so it fails §7.6's handwriting bar and Azure stays the engine. It is registered and uncleared for handwriting (`eval/ocr/README.md`).
**Governs.** §3, §10.3.4.

### 32.13 Grobid for the academic-reference lane
**Decision.** Grobid (Apache-2.0) as a small separate service, for bibliography/reference extraction only.
**Constraint.** `EULEN_UX_BLUEPRINT.md` §13.1 commits to BibTeX/RIS export and reference-manager round-tripping; nothing else in the stack extracts a reference list from a paper. Grobid is purpose-built for it (~0.87–0.90 F1 on independent sets) and emits PDF coordinates, composing with §10.4.
**Ruled out.** A general parser doing double duty (none of the candidates handles reference parsing at this quality); an LLM extraction pass (per-document inference cost for a task a deterministic tool solves).
**Scope.** Scholarly-article input only, never textbooks.
**How scope is enforced.** The book-library batch contains no call to Grobid. An upload reaches it only when all of these hold: the route is a paged PDF, `GROBID_URL` is configured, the document is at most 300 pages, and its text carries a reference-section heading (English or Arabic) — so a lecture handout or a textbook chapter without one costs no call. Grobid is sent the *sanitised* bytes (§7.6), never the raw upload.
**What is done with the answer.** The extracted references are stored (`corpus_document_references`, one row per document) and exported on request as JSON, BibTeX or RIS — `GET /v1/attachments/{id}/references` and `GET /v1/library/items/{id}/references`, `?format=json|bibtex|ris` — with the same citation keys the Writer's bibliography uses. Before this they were extracted and discarded. A failure, a timeout or an unconfigured service leaves the document ready and the export empty; it never fails the ingestion.
**Deployment.** Grobid is not part of any image in this repository: it is the project's own published container, run as a private service and reached at `GROBID_URL`. `OPERATIONS.md` records the recipe.
**Governs.** §3, §16.4.

### 32.14 Embedding dimensionality ceiling
**Decision.** The embedding model must produce ≤ 2000 dimensions.
**Constraint.** pgvector's HNSW index has a hard dimensionality ceiling that several attractive modern embedding models exceed. Choosing a model above it silently forfeits indexed ANN search on the corpus, which is the entire point of storing embeddings.
**Effect.** The model choice is constrained before it is made, rather than discovered after the corpus is embedded.
**Governs.** §3, §10.5, §11.5.

### 32.15 Transactional email — Resend behind an interface
**Decision.** Resend, called through an internal `Mailer` interface.
**Constraint.** §4.15's email-verification gate and §17.4's notification categories both require reliable transactional delivery. Supabase Auth's built-in mailer is explicitly not sized for production signup volume.
**Ruled out.** Raw SMTP with no provider (deliverability becomes an unmanaged problem); coupling verification email to Supabase's mailer (rate-limited, and would split delivery across two systems).
**Reversibility.** Provider swaps behind the interface.
**Since 2026-11-23** the account emails go through it too, handed over by the identity provider's send-email hook rather than sent by the identity provider's own mailer — which is what this record's second ruled-out option asked for (§32.115).
**Governs.** §3, §6.2, §17.4, §32.115.

### 32.16 Abuse controls — Turnstile, disposable-domain check, correlated device signals
**Decision.** Cloudflare Turnstile; a refreshed disposable-domain list as a *signal*, not a hard reject; server-side correlation of a client device signal with IP/ASN/header entropy.
**Constraint.** §4.15 requires CAPTCHA, an email gate and device fingerprinting, and §4.6.1 requires disposable-address rejection to be the *purpose* of email validation — while `EULEN_UX_BLUEPRINT.md` §12.5 requires all of it to stay genuinely unobtrusive. A commercial fingerprinting vendor is a per-MAU cost with no measured abuse to justify it yet.
**Ruled out.** Interactive CAPTCHA on every signup (adversarial-feeling, against §12.5); hard-rejecting on a disposable-domain match (an imperfect list would lock out real students).
**Stated honestly.** An open-source fingerprint is evadable; it raises attacker cost against the actual threat (scripted bulk signup) and a commercial escalation path is named.
**Governs.** §5.1, §6.1, §6.3.

### 32.17 Sentry for error monitoring
**Decision.** Sentry, with PII and credential scrubbing configured before first deploy.
**Constraint.** Track A already uses Sentry; one error-monitoring system across the lab's backends keeps operational practice singular. Eulen's indefinite retention makes unscrubbed error capture a permanent liability, so scrubbing is a precondition, not a follow-up.
**Governs.** §3, §21.1, §25.1.

### 32.18 Export rendering stack
**Decision.** `python-docx`, `openpyxl`, `python-pptx`, and WeasyPrint for PDF via an HTML/CSS intermediate.
**Constraint.** §22.1 makes Arabic output exactly as load-bearing as English. PDF generation requires real text shaping — WeasyPrint renders through Pango/HarfBuzz, which is what makes Arabic glyph shaping and bidi reordering achievable; base-14-font PDF libraries have no Arabic coverage at all.
**Ruled out.** A LibreOffice conversion service (a heavy additional runtime for one format); ReportLab-class direct generation (shaping burden falls on the application).
**Obligation.** Arabic shaping and direction are acceptance-tested in all four formats — the Office writers emit markup and require explicit bidi properties.
**Governs.** §3, §16.4.

### 32.19 Testing stack and the non-optional test list
**Decision.** `pytest` + `pytest-asyncio` + `factory_boy` + `coverage`, plus `ragas` for retrieval evaluation, and the enumerated list in §29.2.
**Constraint.** Most of this architecture's guarantees — safety-content preservation, reasoning/tool decoupling, citation verification, bucket atomicity, licence gating, fork semantics, Arabic export — are properties that fail *silently* in production. A property that fails silently must be asserted by a test or it does not exist.
**Governs.** §29.

### 32.20 One store for transactional data and vectors
**Decision.** Corpus chunks, embeddings, memory and transactional tables share one Postgres instance.
**Constraint.** The primary Postgres carries pgvector as an extension; a dedicated vector database would add a second stateful service, a second consistency story, and a synchronization job between a chunk and its embedding — for a corpus whose scale (hundreds of thousands of chunks, not billions) pgvector handles.
**Ruled out.** A dedicated vector service (new infrastructure against the memory architecture's own explicit "no new database technology" reasoning).
**Revisit trigger.** Measured ANN latency at the p95 target failing at real corpus size.
**Revisitable on proven benefit, by Founder decision (clarification of 2026-10-20).** The single-store decision above stands until then. A source whose benefit depends on a different or additional datastore is judged by the idea rebuilt natively on Eulen's Postgres (one instance or several); a second store is a Founder decision weighed against its demonstrated benefit and the second consistency story named in the constraint.
**Governs.** §4.1, §4.2.

### 32.21 Authorization in application code, not RLS
**Decision.** Application-code tenant filtering, tested per endpoint; RLS only on Supabase-owned tables.
**Constraint.** The security boundary must be exercised by the same tests that exercise the endpoints. RLS policies are SQL the application test suite does not run through, and they fight a pooled service-role connection pattern.
**Ruled out.** RLS as the primary boundary (a boundary nobody tests is a boundary nobody can trust); RLS *and* application filtering (two boundaries that must agree, where a disagreement is a silent bug).
**Governs.** §4.1, §5.3.

### 32.22 Content-addressed attachments
**Decision.** Attachments are stored by SHA-256; forks and duplicate uploads reference rather than copy. The shared object is written only by the ingestion, once it has verified the bytes (§4.3).
**Constraint.** Fork-on-edit (§7.3) makes conversation duplication routine, and the research flagged fork storage as an unpriced consequence. Copying a 200 MB lecture recording on every fork is unbounded cost for zero benefit; the object is immutable, so sharing is safe by construction.
**Governs.** §4.3, §7.3.

### 32.23 Tinybird as append-only sink; Dashboard reads rollups
**Decision.** Tinybird carries the cost ledger, memory event log, retrieval telemetry and usage rollups; the Dashboard reads pre-materialised rollups with a stated staleness bound, except the usage widget, which reads live.
**Constraint.** Tinybird is committed and suited to append, not to frequent single-row update. A stale *usage* number would defeat §18.8's whole purpose — disclosing limits before they are hit — so that one widget cannot tolerate rollup latency.
**Governs.** §4.5, §17.1.

### 32.24 Setup is required, ordered, and still has no server-side state machine
**Decision** (founder, 2026-12-21, replacing "every field is independently optional, and a contextual nudge asks for them"). A new account sets up before it starts: country, display language, theme, preferred name, role, university, major, academic year, in that order. A student's university, major and year are required; a lecturer's university is, and a lecturer holds no major or year; a researcher's university and major can both be skipped. University comes before major, both are picked and never typed, and the backend refuses a major without a university.
**Amendment** (founder, 2026-12-22). A student or lecturer whose university is not in the catalogue may still finish setup: they say it is not listed (`users.university_unlisted`, migration 0091), and owe no university and no major. Nothing is typed in its place, so the profile still names only what the catalogue holds; the model is told they are at a university in the country they gave, and a student's year (`Audience.studies`).
**What stays.** No completion flag and no step counter is stored: `profile_missing` on `GET /v1/me` is computed from the profile and the role, so a change to what a role requires asks existing accounts for exactly the difference. The order belongs to the client; the requirement belongs to the profile edit, and no other endpoint checks it, so an account that has not finished is asked, not broken.
**Constraint.** `AIMWARE_CONCEPT.md` §4.6.2 made every field optional and non-blocking. The founder reopened it because an assistant that does not know whether someone sits exams or sets them gives half of them the wrong help, and a question that changes every later answer is worth asking once. The concept document is the founders' own and is pinned verbatim, so it still reads as it did; this entry governs.
**Governs.** §5.4, §5.5, `eulen/accounts/service.py` (`REQUIRED`, `apply_profile_edit`, `missing_from`).

### 32.25 Context-change acknowledgement is not a generated turn
**Decision.** A university/major change emits a fixed, voice-reviewed `profile.context_changed` signal, not a model call.
**Constraint.** The founder decision fixes the *tone* of the moment. Generating it would spend a student's credits on a settings edit and would make a short, high-visibility string non-deterministic.
**Governs.** §5.6.

### 32.26 Forks inherit no scheduled work
**Decision.** A forked conversation inherits no reminders or standing tasks.
**Constraint.** Fork-on-edit is routine; a task duplicated per fork would multiply silently, spend credits, and produce duplicate notifications — a documented bug class in the reference scheduler implementation.
**Governs.** §7.3, §14.2.

### 32.27 SSE everywhere, with reattachable generation streams
**Decision.** SSE for generation and for asynchronous notifications; chunks mirrored to a Redis Stream keyed by `generation_id`; reconnect via `Last-Event-ID`.
**Constraint.** Deep Research runs for minutes, queued turns must report state over long-lived connections, and agent tasks produce results with no client attached. All communication is server→client.
**Ruled out.** WebSocket (a second connection lifecycle, auth path and proxy story for no bidirectional need); polling (worse latency and more load for the same result).
**Governs.** §7.5, §17.4, §20.3.

### 32.28 Interactive and batch ingestion are separate pipelines
**Decision.** Attachment ingestion and book-library ingestion share a chunk schema and nothing else.
**Constraint.** Their latency, quality and cost profiles are opposite: seconds-scale interactive versus minutes-scale batch on rented capacity. Treating them as one capability forces one engine choice to serve two incompatible requirements — a blind spot the research named explicitly.
**Governs.** §7.7, §10.3.

### 32.29 Context budget decomposed into three structural regions
**Decision.** Region A (stable prefix, never evictable), region B (dynamic context snapshot, appended after A), region C (message surface, evictable with a verbatim tail).
**Constraint.** §4.2.3 requires one shared budget with prioritization and a safety-preservation guarantee, and prefix-cache economics require per-turn-varying content to sit *after* the stable prefix. The naive reading of "system prompt → user prompt → context → memory" as four system-prompt layers would invalidate the cache on every turn.
**Revised 2026-10-17 (§32.93).** "Appended after A" fixed the boundary at the system prompt; §8.2.1 and the snapshot measurement applied the same rule at the next one. Region B's blocks are emitted by cache property — the snapshot and the turn's instant sit *behind* region C, in front of the passages, which stay adjacent to the question. This record's decomposition is unchanged; only the order its blocks are emitted in moved.
**Governs.** §8.2, §8.4, §21.3.

### 32.30 The user-specific prompt is assembled, not generated
**Decision.** Deterministic assembly from profile fields plus ranked memory; no model call.
**Constraint.** §4.5.2 requires auto-generation from onboarding, preferences and history — which assembly satisfies. A model call to write a prompt for a model call adds cost and makes the prompt non-reproducible, which breaks both the cache discipline and any later debugging of an answer.
**Governs.** §8.3.

### 32.31 Compaction merges, never copies forward
**Decision.** A new compaction summarises the original spans plus the previous summary's source range.
**Constraint.** Conversations are retained indefinitely, so summaries-of-summaries would compound degradation without bound — a blind spot the research named with no mitigation anywhere in Eulen's prior documents.
**Governs.** §8.6.

### 32.32 Auxiliary calls append; Council roles are trailing messages
**Decision.** Every auxiliary call replays the unchanged prefix and appends one trailing message; Council panelists differ by trailing role message, never by system prompt.
**Constraint.** A per-panelist system prompt places divergence *before* the shared question, so every panelist pays full uncached input price. Council is the most token-hungry surface in the product, so this is potentially its largest single cost lever. The same rule applies to compaction, memory extraction, titling and Deep Research planning.
**Verification required.** Measure cached-vs-uncached input tokens on the actual served route under both layouts before treating the saving as banked (§33). **Precondition met 2026-08-25:** the route reports cached input separately in 1,024-token blocks, so the comparison is possible. **Measured 2026-09-10** (§33.1 item 4): the trailing-role layout caches **62.4%** of Council's input against **0%** for a per-panelist system prompt, cutting a fan-out's input cost by **46.8%** (`eval/launch/prefix_cache.json`).
**Governs.** §8.6, §9.4, §13.3.

### 32.33 Reasoning is structurally decoupled from tools
**Decision.** The tool-selection function does not receive the reasoning parameter, and a test asserts identical tool sets across all three settings.
**Constraint.** §4.2.4 states the decoupling as a hard architectural requirement precisely so a future engineer cannot accidentally couple High reasoning to a tool flag. A convention would not survive that; a signature that cannot express the coupling does.
**Governs.** §9.5, §15.2, §29.2.

### 32.34 Reasoning-effort mapping — *superseded by §32.103*
**Superseded [DECIDED — founder, 2026-11-07]:** the levels are now the served model's own, each sent under its own name with no step-up mapping, and `none` is a level a student can pick (§9.5, §32.103). Kept for the record; the uniform-offset assertion it names was replaced by `tests/eulen/inference/test_reasoning.py`'s assertions that the levels are exactly the served model's and never aliased.
**Decision.** Four rungs, each one wire state above its namesake: internal rung→`low`, Low→`medium`, Medium→`high`, High→`max`. **Eulen sends `none` on no call whatsoever, and exposes no user-facing level meaning "do not think"** under any name. **[DECIDED — founder, 2026-08-25; supersedes this record's original `low`/`high`/`max` mapping with `off` for internal calls]**
**Constraint.** The served route's vocabulary is `none | minimal | low | medium | high | xhigh | max`, measured directly — it rejects `off` with a `422`, and does so before the balance check, so this is the route's contract rather than an artefact of an unfunded account. The original mapping was derived from DeepSeek's published integration, which describes a different set. Aligning Eulen's names with the route's would put a student's cheapest paid turn on the same setting as an internal classifier and leave the internal rung nowhere to sit but `none`.
**Effect.** Internal classifiers, memory lifecycle and title generation run one rung below the cheapest a student can select, which is both cheaper and correct — reasoning is waste on those calls — without ever reaching a no-reasoning state.
**Enforcement.** The offset is asserted as *uniform* in `tests/eulen/inference/test_reasoning.py`, so moving one rung without the others fails; a separate assertion holds that no value Eulen can send is `none` or any equivalent.
**Governs.** §9.5, §10.2, §11.3.

### 32.35 `dspy` is an offline compiler, never a runtime dependency
**Decision.** Used only to produce a frozen, checked-in prompt artifact, once labelled data exists.
**Constraint.** No fine-tuning is possible (§4.2.1), so prompt/demonstration optimization is the only accuracy lever for the three high-volume internal classifiers. But an optimizer on the request path would add latency, cost and non-determinism to the highest-frequency call in the product.
**Governs.** §9.7.

### 32.36 `Model Experience` documentation convention
**Decision.** Every module contributing model-visible content declares, in its docstring, what text it adds, what it costs, and whether it invalidates prefix-cache reuse. Lint-enforced.
**Constraint.** The founders' economic framing is otherwise unenforceable — a cost increase enters silently in a pull request nobody can evaluate for token impact. This makes it reviewable before production pays for it.
**Governs.** §9.8, §29.2.

### 32.37 Ingestion branch and quality gates
**Decision.** Born-digital vs. scanned branch before any OCR spend; per-page confidence with published precision/recall; repetition detection; script check; flag rather than delete.
**Constraint.** `AIMWARE_CONCEPT.md` §4.3.1 describes the pipeline linearly with no branch and no quality gate. Each omission has a specific silent failure: wasted GPU spend on text-layer PDFs; a garbage page indexed as if it were content; a repetition-collapsed paragraph poisoning retrieval invisibly; an Arabic page decoded as noise. None throws an error; all degrade every later answer.
**Governs.** §10.3.2, §10.3.3.

### 32.38 Bounding boxes and in-code citation enforcement
**Decision.** `(document_id, page, bbox)` on every chunk; verbatim-substring and page-span verification in code before an answer is finalized.
**Constraint.** `EULEN_UX_BLUEPRINT.md` §6.2 promises the passage, not the title, and calls citation grounding the most load-bearing pattern in the product — a promise that silently depends on the parse stage emitting coordinates, which no prior document required. Adding the columns after ingestion means re-ingesting the corpus. A prompt cannot guarantee a citation; a substring check can.
**Governs.** §10.4, §10.12.

### 32.39 Silos are metadata scoping, not separate indexes
**Decision.** One index with metadata predicates and a scope-derived boost.
**Constraint.** §4.4.4 requires three simultaneous layers with graceful fallback as onboarding data thins. Physical separation would triple index maintenance and turn the fallback into multi-query orchestration, with no retrieval-quality gain — the silo is a scoping and ranking concept, which metadata filtering expresses exactly.
**Governs.** §10.5.

### 32.40 Retraction exclusion, not down-ranking
**Decision.** Retracted sources are excluded from grounding entirely; status refreshed on a schedule against Crossref.
**Constraint.** The blueprint decides Crossref/Retraction Watch as the retraction mechanism. Down-ranking still permits a retracted paper to ground a claim, which is precisely the failure the signal exists to prevent, and the reference implementation the research validated excludes rather than down-ranks. Scheduled refresh matters because a source can become retracted after Eulen first cited it.
**Governs.** §10.7.

### 32.41 Elicit raw-retrieval endpoints only — superseded
**Superseded [DECIDED — founder, 2026-09-18]:** Elicit is removed as a dependency and a candidate (§10.8); there is no longer a raw-retrieval endpoint of Elicit's to constrain. Kept for the record — the decision below is what the vendor was held to while it was still a candidate.
**Decision.** `POST /search/papers` and `/search/trials` only; `sessions/reports` and the Research Agent were never called.
**Constraint.** The raw endpoints were verified to return metadata and abstracts with no LLM-generated field; the synthesis endpoints had no raw-only mode. Using them would have inserted an un-inspectable, un-attributable narrative layer into a product whose entire trust architecture is per-claim verifiable grounding — and would have double-processed content Eulen's own model should reason over.
**Ruling that outlived the vendor.** A vendor's synthesis layer is never called, whatever the vendor — the same ruling now excludes Exa's `/answer` and Exa Agent (§10.8, §33.1 item 6).
**Carried constraint.** Full text is unavailable in the general case, so citation verification runs against the abstract span actually retrieved and copy must never imply full-text access.
**Governs.** §10.8, §10.12.

### 32.42 Firecrawl hosted-only
**Decision.** The hosted API only; self-hosting architecturally excluded.
**Constraint.** The SDK is MIT but the server is AGPL-3.0. Calling the hosted API is unencumbered; self-hosting raises AGPL §13 network-use questions for a hosted commercial product.
**Effect.** Recorded as a founder decision point in §28 and §33 rather than discovered later by an engineer optimizing scraping cost.
**Governs.** §10.9, §28.

### 32.43 Fetch escalation ladder
**Decision.** `curl-cffi` → Firecrawl hosted → headless browser; no LLM-driven browsing.
**Constraint.** Cost per document differs by roughly two orders of magnitude across tiers, and no prior document stated an escalation policy at all. Per-step LLM-driven browsing is the most expensive possible way to read a known URL, squarely against the stated economic discipline.
**Revised 2026-10-10 (§32.80).** Rung 3 is a second renderer, not an interaction layer; a PDF escalates to rung 2 only; a response that is not a page does not escalate; every rung's promise about the network is stated and enforced (rung 1 pinned across all validated addresses with no proxy; rung 2 landed-URL check; rung 3 per-request guard).
**Governs.** §10.9.

### 32.44 Four-plus-one capability states
**Decision.** Every retrieval source returns `ok | empty | absent | error | not_checked`; `error` is never presented as `empty`.
**Constraint.** `EULEN_UX_BLUEPRINT.md` §6.2 forbids answering ungrounded while looking equally confident either way — but that discipline currently applies only to *content*. The same failure exists one layer down in *capability*, where four different truths collapse into "I couldn't find anything." Telling a student their coursework lacks something when a provider timed out is a false statement about their coursework.
**Governs.** §10.11, §25.3, §25.5.

### 32.45 Retrieval evaluation harness — two tiers
**Decision.** The harness ships (founder, 2026-08-21). Its design is settled here: a **deterministic, zero-inference tier gating every merge**, and an **LLM-judge tier running nightly and per release candidate, gating releases only**, over a versioned ~200–300-pair gold set that is half English and half Arabic.
**Constraint.** No retrieval-quality harness exists in any prior document, which makes every tuning decision in §10 unfalsifiable, and §22.1's equal-languages standard makes an English-only harness insufficient by definition. But the obvious single-tier implementation puts a recurring inference bill and minutes of latency on every pull request, which is how an evaluation harness gets disabled six weeks after it ships.
**Ruled out.** LLM-judge on every PR (cost and latency on the busiest path; non-deterministic gating). Deterministic-only (cannot measure whether an answer is faithful to what was retrieved). Synthesised gold sets (they encode the retrieval system's own assumptions and pass trivially).
**Efficiency rationale.** Splitting on determinism rather than on scope means the expensive tier runs ~1–2× a day instead of ~20×, while the property most likely to regress silently — retrieval recall — is checked on every change at zero marginal cost.
**Obligation.** The Arabic judge configuration is validated against human-scored samples and its agreement rate published before any Arabic Tier-2 number is treated as evidence. **Status [DECIDED — founder, 2026-10-20/21/22]:** `answers.jsonl` was regenerated on 2026-10-22, after the Tier 2 follow-ups (§10.13), and the validation was re-run on it, with each retrieved context carrying the line the model read above the passage. The second rater is a blind AI evaluator; no person scored it. **The founder waived the human-scored requirement on 2026-10-23**, so a blind AI evaluator, under the pre-registered audit, is the validation this obligation accepts. Documents still say which kind of rater scored.

- **The 2026-10-22 answers' rate was 0.8438 (135 of 160), at or above the 0.70 minimum; since 2026-12-12 no rate is current.** It was measured on 2026-10-24, after answer relevancy became a graded judgment, reusing the raters' blind scores. The founder's pre-registered audit of those raters found nothing that voids them: a second evaluator 0.95, a self-repeat 0.95, and no evaluator departure from the brief. So `judge_agreement.json` was written, and Arabic Tier 2 was not refused. The answers were regenerated on 2026-12-12 on the serving configuration, and that agreement was archived with the answers and judge it was measured on (`eval/gold/v2/validation/archive-2026-10-22/`): Arabic Tier 2 is refused until the protocol is run again on the new answers and on `deepseek-flash`. The cosine metric's 0.8125 is archived in `eval/gold/v2/validation/archive-2026-10-22-cosine/`.
- **No metric is under 0.70.** `answer_relevancy` 0.725 (0.60 under the cosine metric), `context_precision` 0.95, `context_recall` 0.925, `faithfulness` 0.775. The relevancy grade was adopted after three pre-registered rounds (`eval/gold/v2/validation/relevancy/`): fitted once on the development set, it agreed at 0.80–0.825 on 40 held-out answers and 0.79–0.83 on 24 answers scored by a further blind rater. `faithfulness`'s judge is unchanged, and three passes of it ranged 0.775–0.846, so it moves about a tenth between passes.
- **The earlier rates are archived, not substituted.** The 2026-10-21 generation measured 0.7438 (`eval/gold/v2/validation/archive-2026-10-21/`), the 2026-10-20 one 0.6813, under the minimum (`archive-2026-10-20/`), and the 2026-09-09 one 0.8688 (`archive-2026-09-09/`). The rate is bound to the judge model and the relevancy grade it was measured on (`relevancy.INSTRUMENT`, a digest of the grade's instructions, values and count): Tier 2 refuses Arabic on any other, and on any record from before 2026-10-24, which names no grade (B6, 2026-10-03, is why the configuration is checked: the embedding model had changed beneath a validation that did not record it). The judge reads no embedding model (founder decision, 2026-10-24); the `BAAI/bge-m3` pin of 2026-10-03 existed only for the cosine metric.
**Coverage.** A Tier-2 release gate also requires each metric to have scored at least 0.90 of the samples it can be asked about, per language (founder decision, 2026-10-19; `tier2_min_coverage` in the gold manifest, design in §10.13). Without it a mean over the few samples a failing judge answered cleared every floor, so a mostly failed run passed. **Retrieval share.** It also requires each language to have retrieved at least one passage for `tier2_min_retrieval` of its samples (0.78, founder decision, 2026-10-20), because a turn that retrieved nothing leaves every context metric and the coverage denominator and so could not otherwise fail a run (§10.13).
**Governs.** §10.13, §29.2.

### 32.46 Memory on context change — facts are anchored to the context they were learned under
**Decision.** `user_memories` gains `university_id` and `major_id`; a fact applies only while every axis it names equals the student's current profile id on that axis. Applicability is computed at read time and nothing is written when the profile changes. The extraction judge classifies what each fact depends on (`general`, `university`, `major`, `university_and_major`), sees only the facts that apply now, is told the profile owns university and major, and writes the past as `general`. The memory panel lists every stored fact with `applies_now` and lets the student say, and change, what a fact depends on. `users.context_changed_at` lets the extraction job decline a turn written before a move.
**Constraint.** The upstream decision fixed the tone and left the mechanics to implementation. What the mechanics must satisfy: obsolete context must not reach an answer; nothing a student said may be lost or rewritten by a settings edit; a mistaken edit must be undoable by undoing it; the student must be able to see and delete everything stored; and the answer must not depend on a model call at the moment of the change, which has no turn to charge (§18.9).
**Alternatives ruled out.** (a) *Supersede matching rows on change* — the interim: a substring cannot see a fact that does not name the old value or match across scripts and spellings, it was never wired to the profile edit, and a supersession cannot be undone. (b) *A model call at the change that reclassifies every fact* — non-deterministic, costs a call with no turn to attribute it to, and still mutates rows irreversibly. (c) *Delete on change* — destroys what the student told Eulen and forecloses the return. (d) *Blend into the new context* — invents a fact the student never stated. (e) *Compare fact text with the profile at read time* — string matching, again. (f) *A context-version counter on the profile* — a second source of truth beside the ids that already scope retrieval (§10.5).
**Consequences.** The rule is one predicate (`memory.service.holds`) that every read feeding the model goes through, so no path shows a fact from a context the student has left. It uses the same two ids `Silo` scopes retrieval by, so memory and grounded retrieval follow the profile by one mechanism. It is expand-only (migration 0020) and backfills nothing: existing facts depend on nothing, as they always behaved. A fact learned while the profile names no university depends on nothing rather than on a guess. Two defects found on the way were fixed with it: the per-user ceiling was tested against a list capped at twenty and so could never fire (its full resolution, including what happens at the ceiling for the panel, is §32.77), and the judge's revisions were logged as the student's.
**Status.** Decided 2026-09-29 and overturnable, like §16.5's answers; the storage is reversible (drop the columns and every fact depends on nothing).
**Governs.** §5.6, §11.2–§11.7, §26.2.

### 32.47 Deep Research stop condition
**Policy.** Hybrid semantic coverage with lexical consistency and saturation, per-language thresholds and hard batch, search and credit ceilings. Current development thresholds are 0.55 English and 0.70 Arabic. Stopping remains enabled; lowering a threshold or disabling useful stopping to pass validation is not an acceptable calibration.
**Runtime.** Coverage embeds the question and each new passage, normalises passages before pooling per source, and averages the best `min_sources` source cosines. It costs one query embedding plus one embedding per distinct passage text, not one call per round. Every retrieval and stopping embedding is held before execution and its actual receipt is written to the run's ledger. Cancellation and lost leases stop provider work. Cached stopping vectors and recorded round coverage survive worker recovery without re-embedding completed evidence.
**Degradation.** Missing, invalid or failed semantic measurements invalidate the earlier coverage score. Switching semantic measurement off does not apply the semantic threshold to lexical coverage. Ceilings bound the remaining research; this is failure handling, not an efficiency success.
**Existing evidence is exploratory.** `eval/stop/v1` has only 22 authored questions. Arrival variants are correlated, the questions and sources were used in threshold selection, and clause labels automatically preserve curated sources despite judge disagreement. The recorded embedding model is BGE-M3 while the committed economics profile uses Qwen. These data cannot establish independent sufficiency, production answer quality, provider-matched thresholds, or the ≤0.25% safety guarantee. Simulated context token estimates are not measured provider bills or end-to-end latency.
**Acceptance.** Freeze calibration, model, stopping code and thresholds before held-out scoring. Independently review clause sufficiency, evidence agreement and diversity, resolve disagreements blindly, exclude calibration overlap, and cluster related questions, translations, sources and repeated runs. Report premature stops and a valid one-sided 95% upper bound over independent clusters, plus conditional-on-stopping error rates and actual paired baseline costs, tokens, quality, coverage and latency. Unresolved labels, insufficient independent samples or a failing bound prevent closure. A zero-failure per-language exact bound needs at least 1,197 independent units; simultaneous claims for both languages need multiplicity control and more units. No held-out proof or production-efficiency closure is currently claimed.
**Governs.** §12.3.

### 32.48 Recurring monitoring fails honestly
**Decision.** Firecrawl `changeTracking` as the primary signal, adaptive element relocation scoped to monitoring only, honest degraded state, self-pause after N failures.
**Constraint.** §7.4's own UX contract forbids reporting "nothing new" when the task is actually broken — and a restyled course page is the normal case, not an edge case. Relocation is credible but narrow; wiring it into Deep Research would be pointless, since Deep Research has no pinned target.
**Revised 2026-10-10 (§32.80).** The primary signal is the origin's own status, then Firecrawl's verdict where rung 2 supplied one, then the local fingerprint; the check is a fetch down the ladder, and "did not look" is its own outcome (`not_attempted`).
**Governs.** §14.3.

### 32.49 Tool-loop guards and hidden search budgets
**Decision.** Repeat-tool-reminder chained on canonicalized tool+arguments, cooperative per-tool timeouts, and hidden non-model-facing caps on search result count, query count and output characters with round-robin merging.
**Constraint.** Agent tasks, Deep Research and Council all loop over tool calls; a runaway loop spends a student's credits directly. Model-facing budgets would change the tool schema every time a budget changed; round-robin merging gives better coverage per token than concatenate-and-truncate.
**Governs.** §14.4.

### 32.50 Skills carry no privilege
**Decision.** Skill content enters region B as ordinary user-role content; the tool-selection function receives no skill-derived input; a test asserts identical tool sets with and without a skill.
**Constraint.** The upstream decision is that running a skill is architecturally identical to the student typing its instruction. That is a structural claim, and structural claims need structural enforcement, not documentation.
**Governs.** §15.2, §29.2.

### 32.51 Two-stage skill disclosure
**Decision.** A stable catalog of name + bounded description in region A; the body loads only on invocation.
**Constraint.** Eager loading of 40 skill bodies would consume a large fraction of the context budget for content that is almost always unused, and a catalog that changed per turn would break region A's prefix-cache stability.
**Superseded** by §32.112 (founder, 2026-11-12). The catalog never had a way for the model to invoke a skill; the router now chooses on the call it already makes, and no list of skills rides the answer's prompt.
**Governs.** §15.3.

### 32.52 Skill review is an internal endpoint here
**Decision.** The publication review surface lives in this backend, not in Track A's admin.
**Constraint.** Track A's scope is four content functional areas and explicitly no Eulen product logic; putting Eulen product moderation there would breach its stated ceiling. Review needs the skill data, which lives here.
**Scope discipline.** This is the *only* staff-facing capability in this backend, and it exists because publication review is a decided requirement with nowhere else to live.
**Superseded** by §32.112 (founder, 2026-11-12): with no student-authored skills there is nothing to publish or review, and the surface and its secret are removed.
**Governs.** §15.4.

### 32.53 Reference-manager import mechanisms
**Decision.** Zotero and Mendeley via OAuth-authorized Web APIs; EndNote via file import.
**Constraint.** The capability is decided for MVP on every tier. Zotero and Mendeley expose usable web APIs; EndNote does not expose a comparable public sync API, and its practical interchange path is an exported `.ris`/`.bib`/`.xml` file.
**Effect.** "EndNote import" means file import, stated plainly rather than implying a sync that does not exist.
**Token custody (founder decision 2026-10-16).** Zotero and Mendeley grants are sealed with AES-256-GCM under a key ring, `OAUTH_TOKEN_ENCRYPTION_KEYS` (`id:base64key[,…]`, first seals, all open), each value bound to its student, vendor and column; rotation puts the new key first and re-seals with `python -m eulen.workspace.reference_manager.rotate` (`OPERATIONS.md` §6). With no key configured neither vendor is offered — a token is never stored in the clear. Zotero's grant is one API key: OAuth obtains it, Zotero returns it as the token and its secret alike, and every read presents it in the `Zotero-API-Key` header, unsigned. Connecting again revokes the key it replaces.
**Binding a grant to its student (2026-12-08).** The OAuth `state` is held server-side for ten minutes (who asked, and Zotero's sealed request token), consumed once, and Zotero is given it inside `oauth_callback` itself (OAuth 1.0a appends its own parameters to that URL's query, RFC 5849 §2.2) with the request token as a second key. The callback cannot know whose browser it is — the app's `fetch` to `/connect` carries a bearer token and can keep no cookie — so it does not save the grant: it seals it under a fresh single-use handle and sends the browser back to the app, whose signed-in `POST /{vendor}/complete` saves it only for the student who called `/connect`; any other claimant gets `not_found`, the grant is discarded and Zotero's key revoked, as it is for an account deleted before it claimed (`account_deleted`). That closes the account-linking CSRF (an attacker's authorize link approved by a victim) the previous cookie closed, without the cookie. Without `CLIENT_ORIGIN` the callback answers the handle as JSON.
**Governs.** §16.1.

### 32.54 Writer storage model
**Decision.** Structured JSON document content plus append-only revisions, with assistant-authored changes attributable and reversible.
**Constraint.** The decided interaction model is that Eulen drafts *with* the student — suggestions and edits appear in the document, attributable and reversible, never a silent replacement — and every artifact must export to DOCX/PDF/XLSX/PPTX with correct Arabic shaping. Structured typed content makes attribution, reversal, citation anchoring and export tractable; HTML or a rendered blob makes all four hard.
**Governs.** §16.2, §16.4.

### 32.55 Study-group mechanics
**Decision.** Max creates (decided as "Escape", the top plan at the time); **Plus, Pro and Max join by single-use expiring invite, Idle excluded** (founder, 2026-08-21, decided as "Mach and Escape"); **invite-only, no discovery** (founder, 2026-08-21); owner/contributor/reader permissions; **each participant's turns draw against their own windows and entitlements** (architecture); report-and-remove moderation.
**Constraint.** The blueprint fixes scope and tier and explicitly defers permission model, invite mechanism and usage attribution to the implementation phase, which this document is. Pooling usage would let one student's window be drained by others and would deliver a hard block for reasons the blocked student can neither see nor control — which the disclosed-limits principle forbids.
**Ruled out.** All-Max membership (would make the feature unreachable in practice); Idle participation (founder decision — a shared thread is a paid-tier capability); an open share link (one leak makes a private thread world-readable); pooled usage (above).
**Status.** **CLOSED — A4, ratified 2026-09-29.** Creation tier, membership tier and invite model are founder decisions. **Usage attribution and the permission model were this document's own decisions, overturnable, until A4's review re-derived them against every alternative below and ratified both as written; they are no longer open, and no later change may reopen them without new evidence against that record.** The shared thread's own mechanics (§16.5.1) were built on 2026-09-26; within them, excluding private context from a shared answer, building reports, deletion and leaving, and showing members' display names to each other are founder decisions of that date; that a report raises no notification is derived from §17.4's decided categories.
**The A4 review — what was tested.** Four models were set against the workflows a group actually has (a shared exam-prep thread; a light user beside a heavy one; a Mach member beside an Escape owner; a member who leaves mid-answer; a group that outlives its owner):

| Model | Verdict | Why |
|---|---|---|
| **Per-participant (as built)** | **Adopted** | Every credit a turn, its title, its memory work and its Deep Research run costs is held, charged and refused against the participant who asked — verified in `conductor._start` (the reservation is the author's subscription), `chat.jobs` (post-turn calls charge the turn's own reservation) and `deep_research.start`. A hard block is always the blocked student's own window, visible in their own usage widget (§18.8, §26.3's `window_exhausted`). The per-account closed-form worst case that §18.1 sizes every window against holds whatever groups an account is in |
| Owner pays (sponsor) | Rejected | One Escape account's windows drained by up to 49 others: the worst case becomes 50× the half-price bound on which the credit peg was re-decided, and an owner's exhaustion would block everyone for a reason none of them can see. Whose entitlements govern a Mach member's turn on an Escape wallet is a second question with no clean answer |
| Pooled group wallet | Rejected | A new financial entity: contributions, refunds on leaving, free-riding, and a billing relationship Stripe (the sole processor, §19) does not model. Its only benefit — a light user's unspent credit reaching a heavy one's turn — is a discount, and §18 prices every window per account |
| Owner-set per-member allowances | Rejected | The owner would be configuring Eulen's cost model. It re-creates pooling with a dial, and a member's block would again arrive for a reason they cannot control |

Two costs of the adopted model were examined and accepted: a member reading a long shared thread pays for that history in their own prompt (the same cost as continuing any long private thread, priced exactly and disclosed before the block), and a student whose window is spent can still read every thread but cannot ask in one until it refills.

**The A4 review — what it changed.** Ratifying the attribution rule did not make the machinery around it correct; the review found and fixed: **(1)** single-use redemption was not atomic — two concurrent redemptions of one token could both succeed, and a student redeeming two invites at once reached the unique constraint as a 500; redemption now takes the group's row lock and reads the invite again under it. **(2)** A group had no bounds: groups per owner, seats per group and open invites were unlimited (§16.5's *Bounds* row). **(3)** An invite could not be seen or withdrawn once issued. **(4)** Deleting an account left the groups it owned with nobody able to moderate them, and left its shared threads in front of the group (§16.5.1's *Account deletion* row); a deleted account's scheduled tasks also kept running. **(5)** A removed member's row was deleted with nothing recording that they had been there, and the platform-side export (§25.4) held none of the group tables (§16.5.1's *History* row). Each is covered by a test that fails without it.
**Telemetry.** Group activity is read from the history table and from the cost stream's existing per-turn fields joined to the thread; Track A's event contract is a closed set (§23) and gains nothing, and no thread identifier joins the analytics store (`TurnDimensions` gives the reason).
**Governs.** §16.5, §16.5.1.

### 32.56 Notification delivery
**Decision.** In-app via the SSE events stream plus email at MVP, with durable `notifications` rows and a transport-agnostic model.
**Constraint.** MVP is web-only, but Stage 2/3 native clients will need push. A transport-agnostic model means adding push later adds a deliverer, not a schema migration. Durable rows matter because a student who was offline must still see an agent-task result.
**Crash recovery.** Deep Research task results and Council-ready notices are recorded in the same transaction as the run's terminal state and settlement. Stream/email delivery follows commit; a worker lost between commit and channel delivery cannot lose the in-app row. Muted categories and deleted accounts still create no notification.
**Governs.** §17.4.

### 32.57 Auxiliary calls are billed to their triggering turn — *this document's original decision, superseded*
**Original decision (this document's first draft).** `router`, `memory_lifecycle`, `compaction`, `title` and `skill_suggestion` were platform cost, never debiting a student, on the reasoning that billing for a router which runs on every turn makes the credit unit meaningless.
**Superseding decision (founder, 2026-08-21).** They are billed to the turn that triggered them — first through the additive `w_aux` term (§32.68), and since 2026-09-27 at their exact cost (§32.75).
**Effect.** Platform-borne model cost is now limited to calls with no triggering turn, plus failures and Eulen's own corrections — §18.9 is the complete register. The `purpose` taxonomy and full ledger recording are unchanged; what changed is which side of the billing line each purpose falls on.
**Recorded rather than deleted** so the reversal is legible to a later reader.
**Governs.** §9.4, §18.3, §18.9, §25.2.

### 32.58 Dormancy is computed, never materialised
**Decision.** Downgrade sets subscription status; no job deletes or rewrites tasks or state. Entitlement is evaluated at use time. (Skills were here until §32.112 made them every plan's.)
**Constraint.** The decided behaviour is that nothing is lost and re-upgrade picks everything back up *exactly* where it was. A destructive materialisation cannot guarantee exactness, and a failed-card downgrade must be as recoverable as an intentional one, since the product deliberately does not distinguish them.
**Governs.** §14.5, §15.5, §19.5.

### 32.59 Priority admission control with aging
**Decision.** Three priority classes by tier, with wait-time aging on the Standard class.
**Constraint.** The tier matrix decides queue priority, and §4.14 decides that saturation queues rather than fails. Without aging, a busy paid cohort during exam week starves free-tier students indefinitely — which converts "standard queue" into "Idle does not work when it matters," a materially different product from the one decided.
**Governs.** §20.2.

### 32.60 One retrieval-side security choke point
**Decision.** All externally fetched content passes one function performing SSRF guarding (with resolve-then-validate-then-pin), anti-bot detection, hidden-content sanitisation, then boilerplate extraction; every tool exception is credential-scrubbed.
**Constraint.** Prompt injection is decided MVP scope, but every prior document treated it as a user-authored-content problem. Deep Research's whole mechanic is placing scraped stranger text next to the system prompt. Hostname-only SSRF validation does not stop DNS rebinding, which is a real threat for a platform-hosted service. Indefinite retention makes an unscrubbed credential in an error string permanent.
**Reconciled 2026-10-10.** "Every tool exception is credential-scrubbed" was true of no code path: the tool loop returns a fixed string for a failed tool and never renders an exception to the model, and the logging boundary redacts what it writes, so nothing needed scrubbing — `scrub.py` serves the evaluation harness's evidence files. The statement is corrected to what is true, and the module stays for the caller that renders an exception into a conversation. The choke point itself gained its status and body-type check (§21.4, §32.80).
**Governs.** §21.3, §21.4.

### 32.61 Fetch posture — `robots.txt` not consulted
**Decision.** `robots.txt` is not consulted and does not gate a fetch (founder, 2026-08-21), on the basis that this is the effective category norm. Identification, per-host throttling, `429`/`Retry-After` compliance, and the prohibition on bypassing authentication all stand.
**Constraint.** No prior document stated any posture, in a product whose defining research mechanic is "the model picks a URL and the server fetches it," so a default would have been set by omission rather than by choice.
**Retained exposure, recorded once.** The competitive research documents a category peer carrying active publisher copyright/scraping litigation built into its core retrieval model. That risk is accepted knowingly rather than mitigated by this decision.
**Boundary.** This governs web fetching only. It has no bearing on §10.3.1's textbook-clearance gate, which is a separate corpus under a separate, unchanged principle.
**Parameter, 2026-09-17.** The per-host limit is **60 requests/minute (1/s)**, enforced as a Redis token bucket with a burst of 6 rather than a fixed window. Number and mechanism moved together for the same reason. 20/min is a third of the standing politeness norm for an identified crawler that obeys `429`/`Retry-After`, and being stricter than necessary is paid in **retrieval**, not in politeness: a refused fetch is a dropped source (`ThrottledError` → that URL contributes nothing), and the hosts a tighter limit penalises hardest are the ones the Arabic query set leans on (`ar.wikipedia.org`). The mechanism changed because a window admits its whole allowance either side of a boundary, so 20/min could send an origin 40 — a promise broken rather than a measurement rounded. `fetch_host_requests_per_minute` and `HOST_FETCH_BURST` are read from configuration, and §33.1 item 7's harness builds its throttle through the same `build_host_throttle` the request path uses.
**Governs.** §21.4.

### 32.62 PostHog is not adopted for Eulen
**Decision.** Tinybird for Eulen's own analytics; the signed feed for Track A's reporting; no PostHog.
**Constraint.** Tinybird is committed for Eulen and Track A's own architecture explicitly frames PostHog convergence as an option its choice preserves, not a requirement it imposes. A third analytics system would be redundant infrastructure.
**Reversibility.** If convergence is ever wanted, Eulen emits to PostHog additionally; nothing here forecloses it.
**Governs.** §23.1.

### 32.63 Durable outbox for the Track A feed
**Decision.** Events written to `outbound_events` in the same transaction as the state change that caused them; delivery is a worker job; `event_id` is reused verbatim on retry; a `400` is terminal and alerts.
**Constraint.** The contract makes `event_id` the idempotency key and requires reuse on retry; it also states a `400` will fail identically on retry. A fire-and-forget call inside a request handler loses events on any failure between the state change and delivery.
**Governs.** §23.3.

### 32.64 The reconciliation counterpart is defined here
**Decision.** `GET /internal/v1/events?since&until&cursor` — or `recorded_since&recorded_until&cursor`, the recorded-time axis (2026-10-26) — signed with the same shared secret, returning outbox envelopes verbatim; exactly one complete pair per read, and a cursor tagged with the axis it was issued for.
**Constraint.** Track A's nightly reconciliation runs against Eulen's API, and Track A's own plan records that this counterpart does not exist and is built against a test double. Returning a reshaped summary would make reconciliation impossible, since reconciliation compares envelopes. And a sweep over `occurred_at` alone cannot see a late-inserted event whose occurrence predates a window it already swept, which is why the read has a second axis over `created_at` — insertion time, stamped by `clock_timestamp()`, with the recording transaction bounded by Postgres timeouts so a row is visible within 300 s of the instant it carries (§23.4).
**How the recording transaction is bounded (2026-10-27; measured on PostgreSQL 17.10 with each bound at 2 s).** Three mechanisms were measured against the same shapes — work on the server after the insert, the client idle after it, thirty 0.1 s statements after it, and a wait *before* it. A deferred constraint trigger refusing a row older than the bound at `COMMIT` caught all of them with an ordinary error on a connection that stayed usable, but it is a database function in the schema, which §32.67 rules out (`tests/eulen/data/test_portability.py` asserts the schema defines none), so it was withdrawn. `transaction_timeout` set `LOCAL` holds the bound too — timed from the `SET`, cleared at commit — though it ends the **session**, so the caller sees a closed connection, and it exists only from Postgres 17. `statement_timeout` with `idle_in_transaction_session_timeout` stopped the server-side work and the idle client but let the thirty short statements commit 3.3 s after the insert. **Decision:** `Outbox.record` sets all three, `transaction_timeout` only where the server has it, since setting an unknown parameter fails the statement and §32.67 admits a host on 16. On 17+ the bound is hard; before 17 it covers the lock waits and outside calls a recording transaction can actually meet, and not a loop of short statements, which no writer runs. Each is `LOCAL`, so no other transaction the product runs is governed by it. A client-side overlap alone was ruled out as a convention the database does not hold anyone to.
**Governs.** §23.4.

### 32.65 The cost ledger, and reserve-then-settle
**Decision.** Reserve before work, settle against the provider's `usage` block, record every call with `purpose` and real dollars, monitor estimate-vs-settled divergence.
**Constraint.** The credit model was built on assumed token counts, assumed reasoning multipliers and an assumed Deep Research amortization; the first two were replaced by measurement on 2026-09-22 (`eval/economics/`) and the third remains assumed (§33.2 item 2), which is exactly what the ledger's estimate-vs-settled monitoring now verifies. Without reserve-then-settle the per-user worst case stops being closed-form; without the ledger the assumptions never become measurements at the recalibration trigger.
**Governs.** §18.5, §18.6, §25.2, §25.3.

### 32.66 Configuration discipline
**Decision.** One typed settings module declaring every variable; production refuses to boot without required secrets; local/test may take documented fallbacks; a blank value is never an unset one; names are provider-agnostic.
**Constraint.** A silent fallback in production is how a backend runs without the control it believes it has — the same failure mode Track A recorded for its own cache backend. Provider-agnostic naming means a vendor change costs no rename.
**Governs.** §30.3.

### 32.71 Source-priority hierarchy and its default ordering
**Decision.** Retrieval walks a ranked source hierarchy, book library highest (founder, 2026-08-21); the ordering beneath it, the bounded-descent rule, and the configuration-not-control-flow requirement are settled here.
**Constraint.** Two live realities forced this: the book library is a months-long scanning operation that will not be complete at launch, and the Elicit contract was still under negotiation. An architecture in which either is load-bearing would make launch hostage to an operational process and a commercial one. Ranking sources and falling through makes both non-blocking without weakening any grounded answer that *can* be produced. **The second reality has since resolved the hard way and vindicated the design: Elicit was removed outright on 2026-09-18 (§10.8), and the removal cost nothing but a deleted registration** — which is the whole claim this record makes.
**Ruled out.** Hard-coding a source order in control flow (a lapsed or newly-signed contract would then require a code change); unbounded descent through every rung on every turn (multiplies latency and cost for diminishing returns); treating `absent`/`error` as terminal (that is the failure §10.11 exists to prevent, relocated).
**Boundary.** Tolerance for a missing source is not tolerance for misrepresenting which source answered — §22.4's rule that a non-academic source is never presented as an academic one is unaffected, and the response must disclose when it answered from a lower rung.
**Governs.** §10.1.1, §10.5, §10.11, §12.

### 32.73 Outbound vendor pacing — one gate for every content API Eulen calls
**Decision.** Every call Eulen makes to a third party's content API passes one fleet-wide gate, `eulen/knowledge/external/pacing.py`, whose policy is a table of vendor facts in code: a rate, a burst, an optional daily allowance, an optional single-flight lease, an interactive reserve, a cooldown and a failure threshold. The gate is a Redis-backed token bucket evaluated atomically in one Lua script, with every decision reading `TIME` from the broker, and it fails open when the broker cannot be reached. Inside a turn a refusal is a **skip**, never a wait; the retraction sweep, which nobody waits for, waits for a spent rate to refill and for nothing else.
**Why it was missing.** `HostThrottle` lives inside `FetchLadder` and paces *pages Eulen reads*; a provider API call left on the shared client unpaced, so arXiv's "1 request per 3 seconds, single connection at a time, aggregated across all machines under one operator's control" was violated the moment two turns overlapped, Elicit's stated 100/min-per-IP ceiling carried a five-minute IP block nobody was steering away from (Elicit has since been removed as a dependency, 2026-09-18 — §10.8), and a revoked credential cost a live round trip on every turn for ever. Three modules claimed otherwise in their docstrings, which is how the gap survived review.
**Why vendor facts are code and not configuration.** §30.3 forbids vendor-named variables and §32.66 puts every setting in one typed module; a rate limit is a property of a vendor, like its auth scheme. One table also means one owner, so a number cannot have two sources and drift.
**Derivation rule.** A published figure Eulen takes (arXiv's exact 1-per-3-seconds, PubMed's unkeyed 3/s, DOAJ's documented 2/s with its burst of 5, Brave's 50/s less an order of magnitude); arithmetic on the vendor's own published prices where the limit is financial (OpenAlex $1/day ÷ $0.001 a search → 900, less 10%; Springer 500 hits/day → 400, less 20%); and §21.4's existing one-request-per-second norm wherever it is under every figure the vendor publishes (Crossref, Tavily); and the lowest documented plan or tier where the vendor's limit depends on one Eulen does not rely on (Firecrawl's Free plan, CORE's lowest registered tiers). Burst is never arbitrary: it is at least one turn's own calls at that vendor, plus one token a background caller may not spend.
**Constraint.** All penalties exceed the ≤8-second descent budget, so a wait could never succeed inside a turn and skipping is the only honest answer. The gate must be consulted by whichever component *decides* to make the call, so a provider module never sleeps or self-limits. And a refused call must never be recorded as `error` (no vendor was asked) or `empty` (Eulen never looked) — hence `rate_limited`, an OPEN-in-migration-0012 reason.
**Isolation, designed with it.** The academic rung's fan-out gives each provider half the rung's remaining budget and bounds ranking by what is left, so a slow, refused or unavailable provider costs its own results and nothing else. Before this, one `wait_for` over the whole gather let a single provider cancel it and destroy every other provider's results.
**Governs.** §10.7, §10.9, §14.3, §21.4, §30.1, §30.3, §32.11, §32.40, §32.44, §32.61, §32.66.

### 32.67 Platform portability — no exclusive hosting dependency
**Decision.** No vendor may become the platform Eulen is built into. Concretely: the schema uses **only standard PostgreSQL plus pgvector**; identity sits behind an interface (§32.4); `users.id` is Eulen's own UUID with external subjects isolated in `user_identities`; every managed dependency is addressed by a **provider-agnostic connection string**; and no vendor SDK, PostgREST surface, database-function-as-application-logic, or vendor-specific extension appears anywhere in the application. **[DECIDED — founder, 2026-08-21]**
**Constraint.** `AIMWARE_CONCEPT.md` §4.4.3 commits Supabase as the data layer and Railway as the preferred application host, but says nothing about what happens if either becomes unsuitable. Portability is cheap to preserve at design time and expensive to recover afterwards — a schema using vendor extensions, or a `users` table keyed to a provider's subject, cannot be moved without a migration touching every foreign key in the database.
**What this permits concretely.** Running the same application against any other managed Postgres is a `DATABASE_URL` change plus the same Alembic migrations — which is how it moved to Railway Postgres on 2026-10-06. Running against a different OIDC provider is one interface implementation plus a `user_identities` backfill.
**Ruled out.** Supabase client libraries for data access; RLS as the authorization boundary (§32.21 already rules this out on testability grounds — portability is a second, independent reason); vendor-named environment variables.
**Residual dependency, stated honestly.** Password-credentialed accounts still need a hash export or a reset flow on an identity-provider migration (§32.4), and pgvector must exist on whatever Postgres is targeted. Neither is a platform lock-in; both are real work.
**Governs.** §3, §4.1, §4.2, §5.2, §5.3, §30.2, §30.3.

### 32.68 The auxiliary overhead is an additive, measured coefficient — *superseded by §32.75*
*Retained as the record of how auxiliary cost was billed while a credit was a message. With a fixed-dollar credit every auxiliary call is charged exactly, and the coefficient has nothing left to approximate.*
**Decision.** Auxiliary model calls are billed to their triggering turn (founder, 2026-08-21) through an **additive per-turn weight `w_aux`, initialised at 0.4 credits** and recalibrated from the ledger — to **0.8075 on 2026-09-22**, from 648 measured turns (§18.3, `eval/economics/`), superseding the 1.2 of 2026-09-11. Bucket capacities are unchanged. Supersedes §32.57, which is retained as a record of the reversal.
**Constraint.** The founder decision fixes *that* auxiliary cost is billed; it does not fix *how*. Three mechanisms were available and they are not equivalent.
**Ruled out.** (a) **Redefining 1 credit to mean a complete turn including overhead** — arithmetically identical, but it changes the credit values in `AIMWARE_CONCEPT.md` §4.8.1, which are `[DECIDED]`, so it would have this document silently editing a founder decision. (b) **A multiplier on each action weight** — overcharges High-reasoning turns, because the router runs on the internal rung and the memory judge examines content rather than reasoning depth, so the auxiliary cost does not scale with the tier. (c) **Metering each auxiliary call as its own student-visible action** — accurate and unusable: a student would watch their balance move for work they did not ask for and cannot see.
**Why additive wins.** It preserves the decided bucket capacities, prices the work correctly across all three reasoning tiers, and is a single number the ledger can measure and correct.
**Accepted consequence, flagged not hidden.** Effective messages per window fall by the overhead ratio — roughly 29% at the initial coefficient. Whether that is acceptable against §4.8.1's generosity principle is a founder question about bucket sizing, not an implementation detail.
**Governs.** §9.4, §18.3, §18.5, §18.6, §18.9.

### 32.69 Platform-side account export is internal-only, audited, and short-lived
**Decision.** Full per-account extraction exists as an internal, service-authenticated job for platform analysis; it is not a user-facing feature and has no `/v1` surface. Every run is audited before it executes; artifacts are deleted after 7 days; credentials are excluded; soft-deleted accounts are included and flagged. **[DECIDED — founder, 2026-08-21; controls are ARCHITECTURE]**
**Constraint.** The purpose is platform analysis — reconstructing what a turn saw, investigating a quality complaint, building an evaluation set, an abuse investigation — not data portability, and designing it as a portability feature would produce the wrong shape and the wrong access model.
**Why the controls, given no compliance framework is targeted (§4.17).** A capability that assembles one person's complete record in one file is a concentration of risk regardless of what regulation does or does not apply. Auditing before execution, short artifact retention, and credential exclusion are the minimum that makes it operationally safe; none of them is compliance theatre and each is a few lines.
**Ruled out.** Inlining object-storage contents (an archive containing lecture recordings is unbounded); indefinite artifact retention (the source is retained indefinitely, the extract need not be); reachability with a student token (it is not a student feature).
**Governs.** §4.6, §25.4.

### 32.70 Diagrams as code, not as images
**Decision.** Diagram output is a validated text specification, which the server draws; audio summaries are out of MVP scope. **[DECIDED — founder, 2026-08-21]** *Amended 2026-11-23 by founder decision: the client no longer renders a diagram; the server draws every chart and diagram as light and dark pictures (§16.4.1.1). The specification remains what is stored, edited and diffed.*
**Constraint.** `EULEN_UX_BLUEPRINT.md` §14 left alternate-modality outputs genuinely open, and the two candidates have very different costs. A diagram-as-code artifact is output tokens from the model already serving every turn; an image model is a new vendor and a new cost line, and a vision-capable model would touch the `[DECIDED]` provider/model pairing.
**Ruled out.** Image generation (new vendor, new cost, not inspectable, not editable, not diffable); audio summaries (TTS vendor, per-minute cost, and Arabic TTS quality materially weaker than English — a direct collision with §22.1's equal-languages standard).
**Obligation.** The emitted specification is schema-validated server-side before it reaches a client, and Arabic diagram labels are covered by §16.4's export acceptance tests like every other surface.
**Governs.** §16.4, §16.4.1.

### 32.72 Development and evaluation spend is an `activity` dimension, never a `purpose`
**Decision.** Every §18.9 Group D activity is tracked separately, and the mechanism is a
**second, independent dimension on the cost-ledger stream — `activity` — not additional
members of §9.4's closed `purpose` enum.** `purpose` continues to answer *what kind of
model call is this on the request path*; `activity` answers *which piece of development,
evaluation or calibration work incurred this spend*. The two are orthogonal and every
cost-ledger row carries both. **[DECIDED — founder, 2026-08-27]**

**Constraint.** §18.9 closes by stating that every item in its register "is tagged so it
can be summed independently", and §9.4 declares the `purpose` enum **closed** at twelve
members — none of which fits any of Group D's nine activities. Two parts of this document
therefore assumed a mechanism neither provided. The founder requirement that resolved it is
explicit: **the cost of every Group D activity is tracked separately**, Tier 2 and the
one-off experiments alike.

**Why a dimension rather than more purposes.** Four reasons, and the first is decisive:

1. **`purpose` is a native Postgres enum on `generations.purpose`, and a Group D activity
   creates no generation row.** Extending it would mean an `ALTER TYPE` migration adding
   values to a column those values can never appear in — schema change for rows that cannot
   exist.
2. **One `evaluation` member would not satisfy the requirement anyway.** "Summed
   independently" means telling the OCR bake-off apart from the load test. That needs nine
   members on an axis that already means something else, or one axis of its own.
3. **The two questions are genuinely orthogonal.** A Tier-2 judge call is `purpose = chat`-
   shaped work performed for `activity = retrieval_eval_tier2`. Collapsing them onto one
   axis loses the first fact to record the second.
4. **`credit_ledger` is untouched.** Group D spend has no student, no metered action and no
   bucket, so it never reaches the Postgres ledger — the dimension lives only on §25.2's
   per-call stream, and adding it needs **no database migration at all**.

**Shape.** `activity` is a closed enum declared in full from the outset, for the same
reason `purpose` was (§9.4): a value added later leaves every earlier row unclassifiable.
Its members are Group D's nine activities plus `product`, the value every request-path
call carries — so "what did the product cost" and "what did developing it cost" are one
`GROUP BY` apart rather than two systems.

| `activity` | Covers |
|---|---|
| `product` | Every request-path call. The default, and the only value a student's turn can carry |
| `retrieval_eval_tier2` | §10.13's LLM-judge tier, nightly and per release candidate |
| `ocr_bakeoff` | §10.3.4's Arabic parsing acceptance gate (§33.1 item 1) |
| `load_test` | §33.1 item 3's 256K latency and throughput run |
| `prefix_cache_measurement` | §33.1 item 4 |
| `paper_retrieval_comparison` | §33.1 item 6, the paper rung's disposition. The member's name predates the 2026-09-18 re-scoping and is deliberately unchanged — renaming a closed enum's member would orphan the rows already filed under it |
| `web_search_evaluation` | §33.1 item 7's bilingual provider comparison |
| `dspy_compilation` | §9.7's offline prompt compilation |
| `pixel_retrieval_experiment` | §33.1 item 5 — the discovery run 2026-09-16 ($3.52: $0.09 embeddings, $3.43 OCR) and the confirmatory run 2026-09-17 ($1.25) |
| `reasoning_effort_evaluation` | `eval/thinking/`'s judge panel — the judges' own calls. Added 2026-09-25 (founder) when `tools/thinking_judge.py` was found spending with no member to file under; the generations it scores are metered turns and stay `product` |

**Two recording paths, because Group D has two shapes.** Activities that run *inside* the
application (Tier 2 drives the configured provider) record through §25.2's existing
platform-call path with an `activity` set. Activities that are *offline scripts* — the
bake-off, the load test, `dspy` compilation — reach the same stream through a small
development-spend recorder rather than through the application, because they never open a
request. Both produce identical rows; only the caller differs.

**And two *cost* shapes, which is a different axis again.** Several Group D activities buy
things that are not tokens: the OCR bake-off buys pages, the web-search comparison and the
paper-rung discovery arms buy vendor requests. The ledger originally had no shape that could
hold one, so those activities recorded their spend in their own run reports and the register
reported them as zero — "never recorded", displayed as "free", against items §18.9 elsewhere
calls its largest. `cost_kind` resolves that: a row is a `model_call` measured in tokens or a
`vendor_call` measured in the vendor's own billing unit, dollars sum across both, and the
measures are counted apart. Where a vendor reports what a call cost — Exa's `costDollars` — that
figure is used, on the same "reported, not estimated" rule the token half follows with a `usage`
block. Where no unit price is configured, the units are recorded with a null cost and every
aggregate carries `unpriced_vendor_units`, so a `$0.00` line can never be misread as free.

**Ruled out.** Extending `purpose` (reasons 1–3 above). A free-text label (a column nobody
can `GROUP BY` reliably is the reason `purpose` is an enum). A separate datasource per
activity (Group D and product cost would then be unsummable together, which is the specific
thing §18.9's register exists to make possible). Leaving it untracked (the founder
requirement forecloses it).

**Obligation.** The mechanism has since shipped (the closed `Activity` enum,
`eulen/accounts/events/activity.py`, emitted on every ledger row; plan §14). While it was
pending, an activity that spent before it could be recorded was spend that could not be
reclassified afterwards — the same failure §9.4's up-front enum exists to prevent — so any
Group D activity run before then recorded its own spend in its run report, and the
implementation plan assigned the mechanism explicitly rather than leaving it to whichever
phase noticed.

**Governs.** §9.4, §18.9, §25.2, §10.13.

---

### 32.74 Every chat turn runs on the interactive worker, and the request follows it
**Decision.** A chat turn is executed by the ARQ job `run_turn` on its own `interactive` queue, never inside the HTTP request that asked for it. The request records the submission, reserves the author's credits and opens the turn in one transaction under the thread's lock, dispatches it, and streams it back by *following* the generation's Redis stream through one per-process reader (`StreamHub`). A heartbeat and a stalled-turn sweep make a dead worker cost a delay, never a stuck thread. **[ARCHITECTURE — founder direction 2026-09-26: "client disconnect must not terminate turns; evaluate worker/server-side execution"]**
**Constraint.** An answer produced inside the request dies with the connection: a student who changed networks, or an API deploy, ended the answer mid-sentence and left a reservation for the sweeper. A queued turn (§7.9) must start with nobody connected at all, and Stop must reach the process actually generating.
**Ruled out.** (a) **A detached task in the API process** — survives a disconnect but not a deploy or a crash, and a sweeper would still need somewhere to restart work. (b) **The post-turn queue** — a turn is what a student is watching; memory writes and titles must never sit ahead of it, nor it behind them (§24.2's reason for separate classes). (c) **A Redis connection per watching client** — a queued submission may be followed for minutes; one blocking read per process across every followed key keeps Redis load a function of processes, not viewers.
**Accepted consequence.** One more always-on process (`worker-interactive`), and a broker outage now refuses new turns honestly (`provider_unavailable`) instead of answering them in-request.
**Governs.** §7.5, §7.9, §18.5, §20.5, §24.1, §24.2, §30.1.

### 32.75 A credit is a fixed amount of cost, and every action is charged exactly
**Decision.** One credit is $0.001 of cost. Every action is charged the exact catalogued cost of the calls and vendor units it consumed, written line by line to `ledger_lines`; a hold is a refunded prediction; a balance may go briefly negative, bounded by three concurrent actions (uploads apart, §32.148). Windows are sized so a paid tier's worst month costs at most half its price. Students absorb model-price changes; purchased credits are valued when consumed. **[DECIDED — founder, 2026-09-27]**
**Constraint.** A credit pegged to a message is pegged to a model and a price. Each price change re-denominated every balance; each new action needed a weight; auxiliary work needed a coefficient; and a window's worst case was a distributional estimate that measurement showed could exceed a tier's budget.
**Ruled out.** (a) **Keeping the peg and re-deriving the weights more often** — every derivation is still an estimate, and a student's charge still moves with a calibration run rather than with what they did. (b) **Eulen absorbing price changes** — it makes a tier's cost unbounded in the one variable Eulen does not control. (c) **Converting purchased balances on a price change** — a purchased credit that buys a fixed amount of cost needs no conversion, and converting would have to pick a winner on every change. (d) **Holding every action at its worst case** — correct and unusable: a Low turn would hold its full output cap and a student near the end of a window could start almost nothing.
**Accepted consequence.** Paid windows are smaller in real terms than the peg-era windows, and a student sees their balance move by exact, uneven amounts rather than whole messages. **A turn that tokenizes to more tokens is charged for them, in either language**: Arabic is charged its exact cost at the one language-blind rate, with no subsidy, allowance or special rule (founder, 2026-09-27), superseding §22.1.1's 2026-09-22 "same charge" reading.
**Governs.** §12.5, §13.5, §18.1–§18.9, §25.2, §30.4.

### 32.76 Every paid dependency is catalogued, and every one has a ceiling
**Decision.** Every vendor the product calls is priced in the catalog in the unit it bills — Firecrawl and Tavily in their own credits, the hosted browser in session minutes — and a vendor with no price is never called for a student. Every billed read is held at its bound just before it is made. A daily dollar ceiling per billing account, fed by every priced line and asked before every billed call, closes an account for the rest of the UTC day when reached. Stored uploads are bounded by one allowance for every account, and a presigned upload signs its declared length. **[DECIDED — 2026-09-27]**
**Constraint.** §18.1 bounds a student's own spend exactly, and that is the larger part of the bill. What it cannot see is spend no window pays for — platform jobs, retries, loops, defects, growth past a contract — and costs that are not actions at all, such as storage kept indefinitely. Two vendors were metered in the wrong unit, one billed rung was not metered at all, and a hosted browser with no vendor-side cap was reachable from a student's search.
**Ruled out.** (a) **A monthly budget per account** — a month is too long to notice a runaway in; a day bounds the damage to a day's ceiling. (b) **Closing the product when any account trips** — the fuse closes the account it counts, so web search can pause while chat continues. (c) **A storage allowance per tier** — §7.6's per-file cap carries a founder decision against tier multipliers and upgrade prompts, and the aggregate follows it; the 5 GB allowance for every account is confirmed product policy (founder, 2026-09-28). (e) **Pricing Firecrawl at an assumed plan** — the catalog prices the verified plan, or the most expensive self-serve plan until one is verified, so no plan is ever assumed into a student's charge. (d) **Netting free allowances per call** — an allowance is the account's, not any one request's, and the invoice reconciliation is where the difference shows.
**Accepted consequence.** A tripped account degrades what it serves for the rest of the day, for every student; ceilings must be raised as the paying cohort grows, and `OPERATIONS.md` §7 says when.
**Governs.** §16.4.1, §18.9, §18.11, §25.2, §25.3, §32.73.

### 32.77 The memory ceiling is enforced at the write, refuses a student, and never gives up what a student owns
**Decision.** `PER_USER_CEILING` (200 stored active facts, applied or set aside) is enforced in `memory.service.add` — the one function that writes a fact — under the student's per-account lock, so the count and the insert are one decision per student. At the ceiling: **a student's own entry (`POST /v1/memories`) is refused, `409 memory_full`, carrying `limit` and `stored`, and nothing is written or given up.** **Eulen's own inference (the extraction judge) may make room, but only by superseding a fact the system wrote and the student never touched** (`source_turn_id` set and `edited_by_student_at` null), preferring one set aside by a change of context (§11.7), then the least recently updated; with no such fact it learns nothing that turn. A student's edit or re-tie marks a fact theirs. A fact's text is bounded (`MAX_FACT_LENGTH`, 500) whoever wrote it. **[ARCHITECTURE — 2026-09-29]**
**Constraint.** The ceiling existed only in the judge's path — tested against a list capped at twenty, so it never fired — and the panel wrote past it without knowing it was there. What a bound on a student's own data must satisfy: it cannot be bypassed by any writer or interleaving; it cannot destroy something the student asked Eulen to keep to satisfy a request they did not know had a price; a superseded fact leaves the panel, so "superseded" is destruction from the student's point of view; and the student must always have a remedy they control.
**Ruled out.** (a) *Evict for the panel too* — the student asked for this fact, and quietly superseding another to place it removes a fact they may have wanted from the only surface they can see. (b) *Evict the least recently used fact of any kind for the judge* — the judge's guess would outrank a student's own words on age alone. (c) *Never evict; the judge learns nothing at the ceiling* — an active student would stop being learned about at exactly the point Eulen knows them best, when an untouched inference is the cheapest thing in the store to lose. (d) *Check in each route and job* — three writers and a fourth added later; `tests/eulen/memory/test_ceiling.py` holds that nothing but `add` constructs a memory as a property of the source. (e) *A database trigger or check constraint* — application logic in the database, ruled out by §32.67; the row lock on the student (`accounts.ledger.lock_account`, the mutex admissions already use) is portable Postgres. (f) *A count column on `users`* — a second source of truth to keep in step with the rows it counts. (g) *Counting only facts that apply* — a fact from a context the student left is still a row, stored and theirs (§11.7).
**Consequences.** Superseded facts do not count, so a student's remedy is real (a hard delete frees exactly one place) and the audit trail of facts the system gave up is retained under §4.17's indefinite retention: what is bounded is what the student holds, not what history keeps. The same ceiling on every tier, so never an upgrade prompt. Editing never meets the ceiling (it changes a row, it does not add one). The judge's prompt is unchanged: the application decides what a full store means, so the model is never asked to reason about capacity. `users` is locked for the length of a memory write's transaction, exactly as an admission locks it. A write that also changes stored facts (the judge's answer, the review, making room) takes the student's lock first and the facts after it; a panel edit or delete, and a vector landing, hold one fact and wait for nothing else. So none of them can wait for another that is waiting for it.
**Governs.** §11.3–§11.5, §26.3.

### 32.78 A monitoring check is charged when it completes, and never when it could not read its page
**Decision.** A recurring-monitoring check is one metered action, settled after its result is delivered. A check that read its page — `unchanged` or `changed` — is charged its exact cost, so a check that found nothing new costs one scrape and no model call; a check that could not read its target is released whole and what the vendor billed for it is Eulen's, `failed_action`. A check is not run at all once the student's absorbed budget (§18.9) cannot cover one more. Each run records what it charged on its own row (`credits_settled`, `0` where nothing) and a monitoring task states what one check costs before it is created (`check_credits`). **[DECIDED — 2026-09-29, at the founders' direction to close §33.2 item 7]**
**Constraint.** §18.9's attribution rule puts work done to fulfil a request in the student's buckets, and a check that verifies "nothing changed" *is* the request fulfilled. Against that, a page the vendor returned as a block page or as nothing readable is billed to Eulen whatever it held, and the student received no answer for it — which the code charged them for.
**Ruled out.** (a) **Free silence** — it would make the dominant outcome of a monitoring task Eulen's cost, and at the five-minute floor (§14.2) a page that never changes is a free polling engine: 288 checks a day at $0.005 a scrape is $1.44 a day per task, unbounded in the number of tasks, with the student's window — the one bound already sized — taken out of the loop. (b) **Charging every check, including one that could not read its page** — the status quo; it charges for something not received (§18.9 Group B's reasoning), and a restyled or blocked page would drain a student's window three times before the task paused itself. (c) **A per-check floor, or a daily allowance of free silent checks** — a second allowance to size, police and explain, when the student's own window is already the allowance and the exact cost is already one scrape. (d) **Absorbing an unreadable check without a bound** — the absorbed budget is what makes §18.1's worst case exact, and a student who can make Eulen pay for a scrape by pointing a task at a page that never reads has no bound at all.
**Accepted consequence.** A student can spend credits on silence; they are told the price before (`check_credits`) and the cost after (`credits_settled`). A check skipped because the absorbed budget is spent says nothing of the page, so like every other skip it neither counts toward the task's self-pause nor clears the count, and the allowance recovers within the rolling 5 days. A crash between a change being delivered and the check's charge closing may put one change in front of the student twice — charged once — rather than lose it; the fingerprint moves in the same transaction as the charge, so the change is never reported as silence.
**Revised 2026-10-10 (§32.80), ruled-out (a) re-examined.** "Free silence" was ruled out because a check cost one scrape and the dominant outcome would have been Eulen's. A check now reads down the ladder, so the dominant outcome — an unchanged page the cheap rung reads — costs the vendor nothing, and "charged its exact cost" is therefore nothing: the rule is unchanged, the cost it prices fell. The polling bound that (a) was protecting is the five-minute floor (§14.2) and the per-host throttle (60 requests a minute, burst 6), and the vendor-spend bound is the hosted rung's own ceiling (`pacing.POLICIES["firecrawl"]`) and the check's hold, which is one hosted read's worst case.
**Governs.** §14.2, §14.3, §18.5, §18.8, §18.9, §18.11, §33.2.

### 32.79 The memory layer's engineering parameters are measured, not chosen (B6)
**Decision.** The values in §11.5's table, each settled on §10.13's memory arm under `eval/memory/PREREGISTRATION.md`: the embedding model (`Qwen/Qwen3-Embedding-0.6B`, 1024), the keyword arm (Postgres lexemes) and weights (0.45 / 0.45 / 0.10, 120-day half-life), the standing slot (6) and ranked cap (20), the ceiling (200, retained), and the extraction design — the revised instruction without any retirement by inference, an answer schema that refuses what `apply` could not carry out, and a comparison set of the ten applicable facts closest to the message. A stale fact retires by context: every write ties a free axis to the present university or major the fact's words name (`memory.service.bound`), and §32.46's read-time applicability sets it aside on a move. Two new columns on `user_memories` (migration 0022): `standing`, and `embedding_model`. **[ARCHITECTURE — 2026-10-03, with founder decisions D1–D3 and D8 recorded in the pre-registration; D11 2026-10-04]**
**Constraint.** §11.5 delegated all five to this harness, and before B6 each was a figure in code with no evidence. The harness had no memory arm, so one was built: an authored bilingual set (no production store exists to sample), a Tier-1 gate over the product, and a live half spending under `retrieval_eval_tier2`.
**What the measurement found.** Vector-only, Qwen3-Embedding-0.6B beat bge-m3 (+0.049 nDCG@8 pooled; English +0.106, Arabic flat) and did not regress the corpus gold set; because memory and the corpus share one query vector, that was escalated and the founders chose to switch both. The lexeme arm and the adopted weights beat the shipped ranking on held-out queries by +0.141 nDCG@8 (+0.257 with no query vector). Standing preferences were almost never retrievable by relevance, which the founders answered by changing §11.5's mechanism rather than by raising the cap. Retrieval at 200 facts took 57.8 ms p95 when it read every vector into the application; scored in Postgres it takes 9.2 ms, so the ceiling stands. The extraction judge's instruction left the fields it asked for unnamed and most updates were dropped by `apply`; the revision is right on 91% of held-out cases against 43%, with no false additions and no instruction aimed at the model remembered. Asked also to retire a fact the profile had moved past, the judge declined in 70 calls of 72, whether or not the fact was shown or marked — rightly, since an unrelated message changes nothing — while it never stored an enrollment statement and tied scoped facts to their context (0.92 / 0.96). So a stale fact outlives a move only when it was not tied to the context it named, and the fix is the tie, made at write: without the retirement sentence and on the ranking's ten facts alone, the judge is right on 97.9% of held-out cases against 97.4%, keeps every past-tense control, and adds nothing falsely (D11).
**Ruled out.** (a) *A second embedding call per turn for memory* — one more provider round trip on every turn to keep two models (founder decision). (b) *Vector-led weights* — significantly better on the set, but the founders kept the plain-language row as the stronger signal (D2). (c) *Pinning every `preference`* — the panel files every student entry as a preference, so it would pin anything a student types; standing is its own mark. (d) *Superseding a fact deterministically because it names a university the profile does not hold* — a fact about the past ("studied at Yarmouk before transferring") is true and would be destroyed. (e) *Asking the judge to retire stale facts, showing them to it (D8), or marking them (D10)* — 70 of 72 calls declined; it also put inference in the position of giving up facts the student owns (§32.77). (f) *A model call at the moment of a move to reclassify facts* — §32.46 already rules it out: no turn to charge, and non-deterministic. (g) *Neuron-style confidence decay and automatic removal of facts not re-observed* (`shahidcodes/neuron`, studied for D11) — a fact is the student's record, set aside only by context and removed only by them (§4.6); the ceiling's eviction already prefers a set-aside, least recently updated inference (§32.77). (h) *Refreshing a fact's recency when the student restates it* — no measured benefit on the set, and it would need the judge to name a target on `noop`.
**Accepted consequence.** A switch of embedding model leaves vectors that are never ranked with until `memory.reembed` runs. Tier 2's judge reads no embedding model, so the evaluation instrument does not move with the product's (§32.45; until 2026-10-24 it was pinned to `bge-m3`). Region B grows to up to 26 facts (about 350 tokens) for a student whose store has grown. The judge costs §9.6's retry on about a fifth of its calls. A fact that names the student's present university is set aside by a move even when it is about the past ("chose Yarmouk for its scholarship"), unless the student states `general` — the conservative direction, reversible, and visible in the panel; a one-word major name ("Law") ties a fact that uses the word.
**Governs.** §10.13, §11.2–§11.7, §32.14, §8.4.

### 32.80 The fetch boundary is one boundary: monitoring, status and body type, removal, the network, the sanitiser
**Decision.** Six defects in the web-retrieval boundary found by the audit of 2026-10-10 are closed, and three of them change behaviour that earlier records had settled. **[DECIDED — founder, 2026-10-10: the task that closed them authorised changing the behaviour of F1, F3 and F4 where the replacement is proven materially safer, faster, more correct or more production-efficient, and updating this document to match; the evidence is below. Supersedes the parts of §14.3, §32.48, §32.78, §10.10 and §32.43 named in their "Revised 2026-10-10" notes; the earlier text stays on the record as superseded, per the precedence rule.]**
1. **Monitoring reads down the same ladder** as web search (F1). A check calls `FetchLadder` through a `MonitoringMeter` whose ceiling is the student's hold; the target is validated at creation (`admissible_url`) and in full at each occurrence; the excerpt is fenced as untrusted data and defanged; `check_credits` is a ceiling. *Evidence:* the old path reached the network with a student-typed URL through none of the guard, the throttle, the cheap rung or the content gate, and paid a hosted credit per check on every page; the new path was exercised against a private-address resolver (refused before any rung), a host in cooldown (`not_attempted`), a hosted rung refused (`not_attempted`, never `target_lost`), a `404` (`target_lost`) and a page the cheap rung reads (zero credits).
2. **The sanitiser reads declarations** (F2). *Evidence:* the substring rule removed whole articles from `min-width:0`, `min-height:0`, `opacity:0.9`, `font-size:0.9em`, `line-height:0.9` and `width:0%` (constructed), and some content from 5 of 28 live pages (a tenth of one article's text); the new rule is property-aware and still removes `display:none`, `opacity:0`, a one-pixel font, `left:-10000px`, `color:transparent` and `scale(0)`, the last four of which the old rule missed. The extractor was measured to delete ZWNJ, ZWJ, LRM, RLM, ALM and U+06DD from Arabic text (§22.1); they are now carried across it. The Unicode rule is by category, not by list.
3. **A response is a page only if its status is a success and its body is markup or text** (F3). *Evidence:* a real arXiv PDF came out of rung 1 as a 439-character document (and `readable_text` read it as 1,036,855 characters, so it never escalated); `404`, `410`, `500`, `502` and `504` pages with a paragraph of text were extracted, cached and shared. They are now `empty`, a PDF escalates to the parser, and the block statuses still raise.
4. **A removal is bounded** (F4). *Evidence:* the read path never reached the expiry of a removed row and nothing wrote it again; `GONE_TTL` (six hours) bounds it, a returning page clears it, and a legacy row lapses by its own `fetched_at`. `expired` (no caller) is removed.
5. **The network promise is stated per rung and enforced** (F5). *Evidence:* with `HTTP_PROXY` set, `trust_env=False` was measured to *still* connect through the proxy (libcurl reads it); an empty `CURLOPT_PROXY` does not. NAT64 `64:ff9b::7f00:1` and multicast were admitted by `is_global`. Resolution ran on the event loop. A dead first address broke a page with a working second; libcurl's list fallback was measured.
6. **Code, comments and documents say what the code does** (F6): rung 3 is a second renderer and dormant; `/search`, `/map`, `/parse` are not used (the two wrappers were removed); `scrub.py` is evaluation tooling; the endpoints and pipeline order in §10.9 are corrected.
**Constraint.** A security boundary is only as strong as the one route that skips it, and the monitoring route was the one student-supplied URL that skipped all of it. A correctness gate that answers "can I extract text?" where the question is "is this a page?" turns error pages and PDFs into evidence. A permanent shared tombstone turns one transient error into a standing loss for every student.
**Ruled out.** (a) *Keeping monitoring on the hosted scraper and adding a guard in front of it* — closes the SSRF half and keeps the cost and the missing content gate, and leaves two fetch paths to keep in step. (b) *Resolving stylesheets to find class-hidden text* — a rendering engine on the request path for a residue that is stated as a limit instead. *(Revised 2026-10-10, §32.81: the reason first given here — that `antibot.integrity` and `trafilatura` already cover the residue — was wrong, neither reads a style; the decision stands on the measurement in §32.81.)* (c) *Stripping every format character* — corrupts the Arabic §22.1 protects. (d) *A tombstone sweep job* — a scheduled writer for a fact that a bounded read expresses for free. (e) *Running a proxy-aware pin* — a pin through a proxy is not a pin; the proxy is refused. (f) *Pinning rung 3* — a browser resolves names itself; the validation is real and bounded, and the residue is named.
**Accepted consequence.** A self-run browser on a network that reaches Eulen's internals still needs an egress policy (`OPERATIONS.md`). Hiding by class or colour contrast remains undetected by the sanitiser. A student's monitoring check that the cheap rung reads is now free, so the vendor-spend bound on polling is the hosted ceiling and the five-minute floor rather than a per-check charge. `check_credits` is a ceiling and may overstate the cost.
**Governs.** §10.9, §10.10, §14.3, §21.4, §32.43, §32.48, §32.60, §32.78.

### 32.81 The gate reads volume of prose before density, and a page that hides most of itself is kept
**Decision.** Two retrieval-quality defects found by measuring the boundary against a real browser (2026-10-10) are closed. **[DECIDED — founder, 2026-10-10: the task that closed them instructed replacing the integrity floor with a data-backed rule and bounding the sanitiser's removal, on the principle that content is not discarded unless its exclusion is justified with high confidence and ambiguity biases toward retention; the evidence is below. Supersedes the unqualified one-percent floor of §21.4 tier 3 and the unconditional removal of §32.80 item 2; the earlier text stays on the record as superseded, per the precedence rule.]**
1. **The integrity tier reads volume before density.** A large response yielding under `INTEGRITY_TEXT_FLOOR` (200) characters is a shell, as before. The density floor (`INTEGRITY_RATIO_FLOOR`, 1%, unchanged) now applies only while the text is under `INTEGRITY_RATIO_TEXT_CEILING` (1,000). *Evidence:* a clinical-news article of 4,590 characters on 1.5 MB of markup read as 0.30% and was discarded as "a client-rendered shell", with a newsroom article (0.82%), a course page (0.65%) and a health publisher's article (0.90%) — density says how much script a page ships. Among documents of 200–999 characters the densest interstitial or shell measured was 0.0045 of its bytes and the sparsest legitimate page 0.0243, so 1% sits in the middle of that gap and stays; the ceiling sits between the longest interstitial (273 characters) and the shortest discarded page that still produced a document (1,055). Sweeping the ceiling from 300 to 3,000 recovers the same pages from 300 to 1,000 and begins to lose recoverable ones from 1,500; a payload-free denominator was tried and rejected (shells read 0.34–0.58 of it, legitimate pages 0.02–0.29, so it separates nothing).
2. **A page that hides most of itself is kept.** The outermost `hidden`-attribute and `visibility:hidden` regions are exempt from removal when together they hold at least `SHIELD_SHARE` (0.5) of the page's text; hidden regions nested inside one are still removed, and `display:none`, a zero font or opacity, an offset and a clip are never exempt. *Evidence:* against a real browser on 294 pages the unconditional rule emptied 17 (5.8%) — all eleven pages measured from one large study site, which serves its articles inside a `visibility:hidden` mask until its framework runs, and streamed `hidden` placeholders on others — and lost 74,600 characters a person could read. Swept from 0.2 to 0.8 (train/hold-out split by host; again with the dominant host removed) the result is identical from 0.2 to 0.5, within 1,000 characters at 0.7 and first empties a page at 0.8; per-node variants (no aggregate) left three pages empty. Restricting the exemption to the two idioms recovered the same text as exempting every kind of hiding and kept 927 fewer characters of hidden text.
**Measured result, the real `boundary.extract` and `fetch.needs_escalation` before and after, 284 real pages, 14 real interstitials and walls, 22 constructed shells.** Documents 222 → 257; blocked 26 → 2; pages the extractor can read that returned nothing 36 → 1 (a page whose whole body is `display:none`, correctly); visible text recovered against the browser's own account 95.7% → 99.3%; escalations to a billed rung 35 → 11; hidden text kept 159,018 → 173,446 characters, all of it on pages that previously returned nothing (0 on pages that were already documents). On the hold-out hosts (131 pages): documents 102 → 115, blocked 15 → 1, extractable-but-empty 13 → 0, recovery 97.5% → 99.8%, escalations 15 → 1. Zero page that was a document stopped being one and none got shorter. All 6 real challenges, 8 real walls, 21 constructed interstitials/shells (ten localised Cloudflare wordings, PerimeterX, AWS WAF, Kasada, DataDome, Imperva, F5, five client-rendered shells) and the constructed consent wall are still blocked. Extraction latency on the 222 pages that are documents under both: paired median +1.5 ms, p95 +17 ms; a page newly returned costs a median 123 ms to extract where refusing it cost 12.
**Constraint.** A gate and a sanitiser are tuned in one direction by default — toward removing — and a control tested in only one direction removes pages nobody sees go missing: the old pipeline returned nothing for 36 of the 284 real pages measured (12.7%) that the extractor could read, as an `error` or an empty result that reads as the page having nothing to say. What a person can read is the standard the removal is measured against.
**Ruled out.** (a) *Raising or lowering the 1% figure* — it sits in the gap; the defect was where it applied. (b) *A payload-free markup denominator* — separates nothing (above). (c) *Exempting every kind of hiding* — same recall, more hidden text kept. (d) *A per-node share* — leaves a page split across sibling placeholders empty. (e) *Stylesheet resolution, computed-style rendering, contrast heuristics* for class-driven concealment — in a corpus of 94 pages none hid text by class or colour contrast and none of the hidden text carried an instruction; an embedded-stylesheet prototype caught 4.6% of hidden text and removed 2.07 readable characters for every hidden one; a rendered check costs a median 2.8 s and a p95 7.7 s against an 8 s retrieval deadline.
**Accepted consequence.** (i) Text hidden with `hidden` or `visibility:hidden` survives on a page that hides the majority of itself, which needs its author to out-write the page; it reaches the model fenced as untrusted data like any other (§21.3, `passages.defang`, §10.12). (ii) *(Resolved by §32.82 — the empty extraction is now read a second time for recall and, if still empty, escalates on its own signal.)* A response the gate now passes but the extractor reads as empty is no longer escalated by the block it used to trigger: of 284 pages, three (a marketplace, a ticketing site and a retailer's listing) would have returned more from the hosted rung under the old behaviour, against the 35 documents gained. (iii) Hiding by class or colour contrast remains undetected, by measurement a non-issue.
**Governs.** §10.11, §21.4, §32.43, §32.60, §32.80.

### 32.82 The free path is closed: a second look, a browser's decoding, PDFs read locally, pages read together
**Decision.** The internal, non-paid half of the web-retrieval path was reviewed end to end against Firecrawl's current source (apps/api, `scrapeURL`, 2026-10-09), three mature extraction libraries and a real-browser oracle, and five defects found in it are closed. **[DECIDED — founder, 2026-10-10: the task that closed them asked for the escalation decision to be resolved on measured recall, latency and cost, for every stage to be kept, improved, replaced or escalated to a paid rung only when justified, and for content to be preserved when in doubt; evidence below. Supersedes §32.81 consequence (ii) and §33.2 item 10, and the PDF handling of §32.80 item 3 and §32.43.]**
1. **A page is read twice before it is called empty.** Precision first (unchanged); if that yields fewer than `MINIMUM_DOCUMENT_CHARACTERS`, the same extractor reads the same markup for recall. Firecrawl's engine loop judges an engine's result by whether markdown can be taken from it, trying main content and then the whole page; this is that practice with the extractor Eulen already trusts. *Evidence:* over 282 real pages the precision pass returned no document for 25 that a person could read (a financial-reference site's articles, a link aggregator, two Arabic news sites, a retailer, a design tool); the recall pass read 21 of them (257 → 278 documents) and the remaining four are JavaScript shells. Prose recall against a browser's account of the visible text 84.3% → 87.4%; pages with at least 500 visible prose characters of which under 20% reached the output 24 → 16; short-line share (navigation-like lines) 9.0% → 10.5%; hidden text kept +2.9%. Steady-state extraction time on the 257 pages the first pass already read is unchanged (p50 109–111 ms in both trees, alternating runs, best of three); a recovered page costs a median 369 ms. Variants that also switch on a *partial* first pass (`P < 400…3000` and `R ≥ 2…5 × P`) gained at most 0.1 point; always reading for recall gained 2.3 points at 37% more hidden text and was rejected, as the precision default was decided for a reason that still holds.
2. **The third escalation signal is the outcome.** `FetchLadder._judge` runs the pipeline (in a thread, memoised on the response so the caller does not pay again) and escalates when no document results from either pass; the count of 400 characters of crude markup text is removed. *Evidence:* with both passes in place, escalating on a missing document concerns 4 of 282 pages and 2 were useful (+4,195 characters); escalating on an extraction under 500 characters, under 1,000, or under 2,000 where the page is four times larger than what was extracted, concerned 29, 53 and 50 pages with 7, 12 and 18 useful; the old crude count concerned 9 and none gained a document. The hosted rung's Free-plan ceiling is 1,000 credits a month, so a rule whose yield is 23–36% is a rule that spends the scarce credit where it is least likely to matter. Not adopted from Firecrawl or Crawlee: a per-domain learned preference for the cheap engine (Firecrawl's `engpicker`, Crawlee's adaptive crawler) — after items 1 and 2 four pages in 282 are left for it to help.
3. **A body is decoded the way a browser decodes it** (`decode.py`): byte-order mark, header charset, a prescan for `<meta>`, then detection (`trafilatura`'s, i.e. `charset-normalizer`); a `<meta>` naming UTF-16 is ignored, the Latin-1 family is read as windows-1252 and a label the standard does not name is ignored, as the standard says. *Evidence:* the same Arabic article served in eight encodings and declaration places: four were returned as replacement characters before and all eight read correctly after; 2 of 298 real pages declared a non-UTF-8 charset in markup.
4. **A PDF's text layer is read locally**, in a child process as a page is (`pdf.py`, `reader.py`, `FetchPolicy.pdf_max_bytes`, `knowledge/pdfium.py`). *Evidence:* of 18 real PDFs (English papers and lecture notes, Arabic syllabi and lectures, one scanned Arabic book) 17 were read without the paid parser, p50 133 ms and p95 478 ms; 82 credits ($0.205) were not spent on those 17 and the model received 424,025 characters where the first four pages' text layers, the most the parser reads, hold 130,490 (3.2×; 40,000 per document is the new cap, query-independent because the cache is shared). Arabic: PDFium returns each line with its words reversed (*"الدراسي للمقرر األكاديمية المتطلبات"* for *"المتطلبات الأكاديمية للمقرر الدراسي"*), `pypdf` returns the logical order on born-digital files and mangles a scanner's OCR layer, and a word-level check cannot see order; an Arabic page is therefore read by both and kept only where they share at least 75% of their words (0.79–1.00 on 31 of 32 born-digital pages measured and 0.67 on the other; 0.33–0.73 on the scan). A page of at least sixty words with under 1% function words is not language (a syllabus whose font map decodes to Arabic letters and no Arabic words), and a document of which most pages are not vouched for climbs to the hosted OCR. A PDF is not readable truncated (PDFium refused 5, 3 and 1 megabytes of a 6.7-megabyte file), so it has its own byte cap (25 MB). PDFium is not thread-safe, so every use takes one process-wide lock (`render.render_pages` included).
5. **The pages of a search are read together, under a deadline of their own.** Three pages used to be read one after another under the rung's single deadline, so a slow third took the first two with it. *Evidence:* sampling three pages from 284 measured (fetch median 0.46 s, p95 1.8 s; extract p95 0.9 s): at a four-second read budget the sequential design lost the whole rung in 13.1% of searches and at five seconds in 6.5%; read-phase latency median 2.47 s → 1.32 s, p95 5.39 s → 3.92 s; mean documents per search 2.34 → 2.65 at four seconds. A page unread at the deadline is cancelled and the rest are used; if none finished the rung is an error, as before. Reading together introduced one race, which is closed: two billed reads asking at once each extended the reservation they were handed and the second overwrote the first, a hold taken from the student's window and never settled, so top-ups are serialised (and a test that fails without the lock proves it). Extraction runs off the event loop (`asyncio.to_thread`): p95 0.9 s and a ten-second worst case would otherwise stall every request in the process.
**Constraint.** Precision, the gate and the sanitiser were each tuned toward removing, and the cheap rung was the only one that could not recover from its own mistakes; the rungs above it exist to recover from the defects of the one below, and each of them is a vendor, a credit and a round trip. A page a person can read, a PDF that has its text, and an Arabic site written in 2009 are all things the free path can serve.
**Ruled out.** (a) *Retrying a transport failure before escalating* — 0 of 22 failed fetches succeeded on an immediate retry (dead hosts, TLS faults, timeouts). (b) *Firecrawl's prompt-injection guard* (a small-model classification of every page that aborts the scrape on a detection) — an inference call per page and a discard on ambiguity; Eulen's controls are structural (untrusted-data framing, delimiter defanging, no tools in chat, §10.12) and keep the content. (c) *Firecrawl's selector-list main-content removal* — cruder than `trafilatura`; only its fallback-to-whole-page policy is taken. (d) *Another extractor in place of `trafilatura`* — over the same 282 pages readability-lxml produced 239 documents, jusText 234, Goose3 231 (prose recall 82.2%, 74.2%, 57.5%) against `trafilatura`'s 257 (84.3%) and its recall mode's 278 (89.7%); Resiliparse read 261 at 88.5% recall but with 15.3% navigation-like lines and 1.7× the hidden text, and adds nothing after the recall pass (+2 pages). (e) *A paid rung for a thin extraction* (item 2). (f) *Parsing Office documents locally* — two Office files among roughly a hundred results sampled, and the hosted rung converts them; recorded as a measured gap not worth a code path yet. (g) *Passing an explicit `maxAge` to Firecrawl* — its cache is its own and a hit changes what Eulen pays, not what it reads; there is no measurement here to set it by. (h) *Self-hosting a browser for rung 3* — it stays dormant: the pages it could rescue after items 1 and 2 are 2 in 282.
**Accepted consequence.** (i) Navigation lines reach the model on pages only the recall pass can read: 10.5% against 9.0% short-line share; a page that would otherwise be absent is worth a line. (ii) A PDF's reading order is the reader's: two-column pages and tables are as the text layer orders them, which the hosted parser's layout analysis might do better for the four pages it reads; 40,000 characters of the first pages is a deliberate cap, not the whole of a book. (iii) Text a PDF draws invisibly (an OCR layer, white on white) is indistinguishable from visible text in its text layer and is untrusted data like everything else here. (iv) A PDF whose text layer is garbled in a way both readers share is caught by the function-word floor only on Arabic and English; other Latin-script languages are treated as unvouched and climb to OCR, at the price of a wasted credit.
**Governs.** §10.9, §10.10, §14.3, §21.4, §32.43, §32.60, §32.80, §32.81.

## 33. Open Items

The founder decision round of **2026-08-21** closed nine of the sixteen items this register previously carried, and changed the character of the rest. What remains divides into two kinds, and conflating them is how an open item stops being tracked:

- **§33.1 — Empirical.** Answered by running something, not by choosing something. Per founder direction, these are **delegated to implementation time with a standing selection rule** (below) rather than held for a decision.
- **§33.2 — Genuinely undecided.** Still requires a judgment nobody has made.

**The standing selection rule for every empirical item, per founder direction (2026-08-21):** run the experiment at implementation time and adopt whichever option delivers the **highest efficiency, confidence and accuracy** on its stated measure. No further approval is required to act on a result. Two constraints bound that authority — they are the edge of it rather than exceptions to it: an outcome may not adopt anything that contradicts a **current** `[DECIDED]` constraint — current meaning the latest founder decision on that subject, not whichever document states it (item 5 below is the one live case) — and an outcome that would change a **user-visible entitlement or price** returns to the founders rather than being applied.

### 33.1 Empirical — delegated to implementation

| # | Item | What it decides | How it is settled |
|---|---|---|---|
| 1 | **Arabic OCR / parsing acceptance gate** | The ingestion engine (§10.3.4) | KITAB-Bench + Misraj-DocOCR + 20–30 real scanned Jordanian pages including phone captures + ~10 digital Arabic PDFs, scored on reading order, text fidelity and table structure with `pdfplumber` as the measurement harness (Arabic truth is transcribed, never derived from it, §32.88), then re-scored through §10.13's Tier 1. **Covered handwriting**, since §7.6 accepts handwritten notes from day one. ~3–4 days. **This was the highest-priority experiment in the program.** Bounded downside: page images are retained (§4.3), so a wrong engine costs re-OCR compute, not re-scanning — **the genuinely irreversible variable is scan capture quality, which should be standardised before the first university is scanned**. **Both halves are now produced and measured**: the engine decision and its per-language numbers are in `eval/ocr/acceptance-v1/report.json` (with a 95% bootstrap interval per cell and cases split by `capture`), and the capture standard is `eulen/knowledge/ingestion/capture.py`, whose thresholds are read off the degradation curves in `eval/ocr/capture-quality-v1/report.json`. The corpus's sourcing, including why e-Marefa's subscription text is excluded and how Arcif frames the journal selection, is `ARABIC_OCR_CORPUS_SOURCING.md`. **The Jordanian scan bucket still does not exist** — the scanning operation produces it, it is non-gating by decision, and when it arrives it is a bucket, a re-run and a new fingerprint |
| 2 | ~~**`w_aux`, the auxiliary overhead coefficient**~~ | ~~Effective messages per window (§18.3)~~ | **CLOSED 2026-09-27 — superseded.** Auxiliary calls are charged exactly (§18.6); the coefficient's measurement history is kept in `OPERATIONS.md` §7. What is still empirical is each model's hold calibration, re-derived by `tools.economics_calibration derive` and checked by `--check` |
| 3 | **Throughput and latency at the real 256K operating point** | Whether 256K is practical at all (the §20.2 semaphore is a separate, already-settled decision) | **Measured 2026-09-30 for the input point** (`eval/launch/load_test_256k/`): 262,144-token prompts, **200/200 requests, 0 failures** at concurrency 1 and 8, TTFT p50 ≈12 s, estimate reconciled +1.94% — 256K is practical and the ceiling can be operated at. The §20.2 semaphore is **not** this item's question: `INFERENCE_MAX_CONCURRENCY` is a decided 400, beneath DeepSeek's documented 2,500 per account (§20.2, §32.103). Verify offline with `tools.load_test --verify-evidence` |
| 4 | **Prefix-cache behaviour and pricing on the real route** | The size of Council's cost saving (§32.32) | **Precondition settled 2026-08-25: the route does report cached input separately, in whole 1,024-token blocks** — an identical 1,332-token prefix replayed came back as 308 uncached + 1,024 cached, so §32.32's saving is measurable and §25.3's cached-versus-uncached ratio is a live metric rather than a constant zero. A prefix *below* one block reports zero however often it is replayed, which is a threshold rather than an absence — a measurement taken under it answers nothing. **Settled 2026-09-10:** DeepInfra prices cached input at $0.015/M against $0.06/M uncached (`eulen/accounts/pricing/catalog.toml`), and Council's trailing-role layout caches 62.4% of its input, saving 46.8% of a fan-out's input cost (`eval/launch/prefix_cache.json`) |
| 5 | **Pixel-space retrieval as a ranking signal** | Whether OCR-then-chunk is the right pipeline (`EULEN_REPO_RESEARCH_SYNTHESIS.md` §2.13's documented non-comparison) | A bounded experiment on ~50 books in both languages: visual embeddings for ranking, OCR text for quoting. **The one bounded case:** the served model is text-only, so an outcome requiring a vision-capable model would touch the `[DECIDED]` provider/model pairing (§4.2.1) and returns to the founders rather than being adopted. **Discovery run 2026-09-16 — `do not adopt` on the pre-registered `fusion` arm; the bounded case never fired:** pixels reached the ranker and never the generator, so the pairing was untouched. On 74 documents, 6,026 pages and 859 human-written queries, the pre-registered `fusion` arm gained **+0.0086** nDCG@10 pooled, interval **[−0.0525, 0.0608]** containing zero, with Arabic significantly worse (**−0.1282**). Two pre-specified arms the rule did not name — `visual+text` (**+0.1480** pooled) and `fusion+text` (**+0.1101**) — beat text significantly in *both* languages, and on table/figure evidence the image arm gains **+0.2157**. Recorded as the substantive finding and as what a confirmatory run should pre-register, not as an adoption (`eval/launch/pixel_retrieval.json`). **Confirmatory run 2026-09-17 — ADOPTED as `visual+text`.** A pre-registered confirmatory run on a disjoint 26-document / 230-query corpus (`eval/pixel/confirmatory-v1/PREREGISTRATION.md` §10) passed both hypotheses; the tie-break resolved to **`visual+text`** — page image and its page's own OCR text embedded together by `nvidia/llama-nemotron-embed-vl-1b-v2`, ranking pages directly. Pooled Δ nDCG@10 **+0.1521** [0.0966, 0.2186]; Arabic **+0.1332** [0.0722, 0.2014]; English **+0.1952** [0.0874, 0.3590]. Shipped as `library.VisualPageSource` over `corpus_page_embeddings` (migration 0013), licensing recorded in §28 (`eval/pixel/confirmatory-v1/confirmatory_decision.json`) |
| 6 | **The paper rung's disposition — Exa and Firecrawl against Eulen's free academic stack, bilingually** | Whether either is a complement, a fallback, a replacement, or unused (§10.9) | **Re-scoped 2026-09-18 by founder decision: Elicit removed as a dependency and as a candidate, Exa named in its place.** The item never depended on Elicit — its question is §10.9's three outcomes, answered against what Eulen has for free. **Settled 2026-09-18 — neither vendor adopted on the academic rung; the incumbent is the finding.** 100 bilingual queries, five arms, 4,213 works graded 0–3 by the production model blind to provenance, Arabic grader validated at **0.85** binary agreement against an independent rater who scored first (floor 0.70). Both vendors are complements *on the pre-registered measure*: unique relevant works beyond the free stack **+8.46/query [8.04, 8.86] en and +7.06 [6.20, 7.84] ar for Exa**, **+6.48 [5.54, 7.40] and +5.42 [4.44, 6.32] for Firecrawl**, every interval excluding zero. **Neither is adopted, for reasons the recall measure does not price.** Exa costs **$7/1k searches — $6.58 per 1,000 academic-eligible turns at Eulen's own measured 0.94/turn, ~140 turns against Idle's whole $1.00 COGS ceiling** — is **60% open-access eligible against the free stack's 90%**, and **trains its models on query text on every plan below Enterprise** (ZDR is Enterprise-only). Its ToS §4.2(a) also bars reproducing or displaying material obtained through the Services except as expressly permitted, with no API-terms carve-out of the kind Elicit published, and §5.4 points at a literal `[LINK]` where the DPA belongs. Price alone returns this to the founders under §33.1's own bound. **Firecrawl's rung failed for a different reason, and it has since been fixed in Eulen's code:** `read_paper` returns an empty passage list on **81%** of papers asked, so §10.9's rung went `EMPTY` on about two turns in three — while `search_papers`' titles, abstracts and identifiers, which the rung discarded, were free and materially additive. **Redesigned the same day**, per §10.9's current text: the rung is now abstract-level with passage enrichment, sharing rung 3's retraction-exclusion and credibility pipeline (`candidate_ranking.py`), with a resolvable locator per identifier and no blanket Arabic short-circuit. **The finding worth more than the verdict:** the free stack's precision@10 is **0.158 en / 0.071 ar** on student-shaped questions. Both vendors look strong mostly because the incumbent is weak, and two free causes were identified — OpenAlex is unreachable on Arabic questions because of Eulen's query shape, and the rung has no query construction at all. **CLOSED — no remaining precondition.** `eval/launch/exa_vs_firecrawl.json`, `eval/papers/PREREGISTRATION.md` |
| 7 | **Web-search provider, Arabic side** | Tavily vs. Brave (§32.11) | **Brave before Tavily.** Arabic `rung_yield` saturated (0.92–1.00 everywhere), so the primary metric did not decide; the third tie-break, **Arabic p95, separated 6.2× (728 ms vs 4,531 ms)**; `reachable_at_3` corroborates at +0.580 [+0.340, +0.820]. Both providers are told the turn's language as a preference. **Legal/commercial compatibility: both COMPATIBLE**, Brave attribution is optional and §10.10's cache is permitted. Both sit behind DeepSeek's Search API in discovery's order (§32.11). **CLOSED — no remaining precondition** |
| 8 | **Arabic language-verification thresholds** | **Closed 2026-09-30.** The check no longer drops anything (§10.7.1); the resolver's threshold (`arabic_verification_ratio`) only decides which label a work carries, and the campaign measured the plan without a drop | Nothing |
| 9 | **OpenAlex: metered API vs. self-hosted bulk snapshot** | Whether academic search carries a per-query fee or a storage-plus-refresh cost (§10.7.2) | **Settled 2026-09-10 — stay on the metered API; do not build the snapshot.** The router's real invocation rate is **0.88 academic consultations per turn** (187/212, counted), so the $1/day allowance covers ~34,500 turns a month and the snapshot cannot win on cost at launch volume (`eval/launch/openalex_metered_vs_snapshot.json`) |
| 10 | **Memory-layer engineering parameters** (B6) | §11.5's cap, ranking weights, embedding model and dimensionality, per-user ceiling and extraction prompt | **CLOSED 2026-10-03** on §10.13's memory arm — values in §11.5, decision §32.79, record `eval/launch/memory_parameters.json`, method and deviations `eval/memory/PREREGISTRATION.md`. Stale facts retire by context at the write path (D11, §11.7) |
| 11 | **Tool-token accounting on a reconciled call** | Whether `count_tools` is the provider's own count, and therefore what a tool-bearing hold should predict | **Conditional on future tool support, and deliberately unmeasured today.** The estimate adds each tool's wire JSON to every hold (`_estimated_input_tokens`), and §12's deep-research rounds do send a tool, but `tokens.reconcile` runs only on the chat turn (`eulen/chat/turn.py`) and chat requests carry no tools (`tests/eulen/chat/test_tool_offering.py`) — so the term has never been compared against a provider's `usage`. Settled by bringing a tool-bearing call under reconciliation — a chat surface that offers tools, or §12's loop — and adopting the term the provider's own count confirms; §8.7's 10% tolerance and 30% alert stand unless that measurement says otherwise (§8.7) |

**Where each item stands, and the evidence behind it, is kept in `OPERATIONS.md` §7** — a result belongs beside the command that re-runs it, and this register records what each item decides and how it is settled.

### 33.2 Genuinely undecided

| # | Item | Status | What it blocks | What closes it |
|---|---|---|---|---|
| 1 | ~~**Elicit's actual licensing terms and cost for an embedded, multi-user product**~~ | **CLOSED by founder decision, 2026-09-18 — Elicit is removed as a dependency and as a candidate.** Elicit never answered the Enterprise-plan enquiry; its remaining commercial plans do not meet Eulen's production requirements and there is no usable free API plan. The question is therefore moot rather than open: there is no contract to establish. **The pre-re-peg Deep Research weight loses its basis with it** — that number was `$49/month ÷ an assumed 100 calls/month`, the seat it amortised is not being bought, and the weight was re-pegged to **≈663** on 2026-09-22, then removed on 2026-09-27 | Nothing. It previously blocked item 2 | **Closed, and the bookkeeping is done**: the `ElicitProvider` module, its `elicit_api_key` setting, its `pacing.POLICIES` row and every directly related reference, test and stale doc mention were removed in a dedicated dead-code cleanup. Item 2 is closed too: Deep Research is charged its exact calls (§12.5) |
| 2 | ~~**Numeric "limited" Deep Research allowance on Mach**~~ | **CLOSED by founder decision, 2026-09-27 — one run per rolling 5 days** (§12.4) | Nothing | Enforced by `deep_research_plus_run_cap_per_5d` (Pro's two runs by `deep_research_pro_run_cap_per_5d`); a run is charged its exact cost against the plan's windows besides |
| 3 | **Arabic-*specialist* index access** | **Narrowed, not closed** (§10.7.1). The free path exists and is in MVP — DOAJ and OpenAlex, both verified by live call 2026-08-21. What remains unreachable is e-Marefa, Shamaa and Arcif, all subscription or negotiated with no public API found | Nothing today. Arabic academic grounding works through the free path and the language-agnostic plan of §10.7.3 | A licensing conversation, if depth of Arabic coverage ever justifies one. Same class as Scopus/IEEE/ScienceDirect |
| 4 | ~~**Memory handling on university/major change**~~ | **CLOSED 2026-09-29.** Facts are anchored to the university and major they were learned under; whether one applies is computed from the profile at read time, so a change writes nothing and changing back restores (§11.7, §32.46) | Nothing | — |
| 5 | ~~**Bucket capacities, if `w_aux` measures high**~~ | **CLOSED by founder decision, 2026-09-27.** The capacities are re-decided against an exact worst-case bound (§18.1) and `w_aux` is superseded | Nothing | — |
| 6 | ~~**Study-group usage attribution and permission model**~~ (A4) | **CLOSED 2026-09-29 — ratified.** Per-participant attribution with no pooling, no sponsor and no allowance, and the owner/contributor/reader permission model, were re-derived against every alternative and confirmed (§32.55). The review also bounded groups, made redemption atomic, added invite listing and revocation, made account deletion leave groups, and added the group history (§16.5, §16.5.1) | Nothing | — |
| 8 | ~~**Per-tier web-search caps**~~ | **CLOSED by founder decision, 2026-09-27** — Idle 13 / 45, Mach 34 / 112, Escape 83 / 270 credits (§18.1, §18.2), inside the worst-case bound | Nothing | — |
| 9 | ~~**`economics/` models one pool, the product has two**~~ | **CLOSED** — `economics/eulen_economics/buckets.py` models the web-search pool as its own buckets, at the decided caps | Nothing | — |
| 7 | ~~**Billing a no-result recurring-monitoring run**~~ | **CLOSED 2026-09-29 — a check that completed is charged, silence included; one that could not read its target is never charged** (§14.3, §18.9, §32.78) | Nothing | Implemented and verified: `CheckOutcome.completed` decides, `tasks._run_monitoring` settles or releases, and the absorbed budget bounds the uncharged case |
| 10 | ~~**Escalate on an empty extraction?**~~ | **CLOSED 2026-10-10 (§32.82).** Resolved by measurement and decided: a page is read a second time for recall before anything is spent (25 empty pages became 4); the hosted rung is reached when *no document* results from both passes (4 of 282 pages, half useful) and not when one has merely less text than rendering might find (23–36% useful, against a Free plan of 1,000 credits a month); the old count of characters in the markup (9 escalations, none useful) is removed | Nothing | Implemented and measured: `boundary._extract_text`, `FetchLadder._judge` |

### 33.3 Closed by the 2026-08-21 decision round

Recorded so a later reader does not reopen them by mistake.

| Former item | Resolution |
|---|---|
| Attachment-type allowlist | Set — the day-one list in §7.6; video excluded |
| Per-conversation attachment aggregate and tier multipliers | Dropped — per-file cap only; credit metering already bounds volume more tightly (§7.6) |
| Alternate-modality outputs | Split — diagrams-as-code in scope; audio summaries out of MVP scope, named explicitly (§16.4.1) |
| User-facing full-account data export | Not in scope; replaced by platform-side export (§25.4) |
| Firecrawl self-hosting | Hosted-only, confirmed (§32.42) |
| Whether the retrieval evaluation harness ships | It ships; two-tier design settled (§10.13, §32.45) |
| Platform lock-in to a single vendor | Portability is now a stated requirement with its own decision record (§32.67) |
| Whether auxiliary model calls are billed | They are, folded into the triggering turn (§18.3) |

### 33.4 Cross-document consistency — resolved

**The credit-pool contradiction is closed.** `EULEN_UX_BLUEPRINT.md` is the authoritative basis (founder, 2026-08-21), and the two agreed buckets are preserved. Every document in the repository now says the same thing, and **this document was the one that changed**:

| Document | Says | Status |
|---|---|---|
| `EULEN_UX_BLUEPRINT.md` §10.2, §10.4 | Two pools; two independent budget bars | **Authoritative — unchanged** |
| `AIMWARE_CONCEPT.md` §4.8.4 | "Web search draws from a separate, distinct quota" | Consistent — unchanged |
| `USAGE_LIMIT_RESEARCH.md` §3.3 | "Eulen's own text/attachment pool vs. separate web-search quota split" | Consistent — unchanged |
| `docs/evaluations/competitors/PAPERGUIDE_RESEARCH.md` §12 | "attachments and text share one pool while web search draws a separate [quota]" | Consistent — unchanged |
| **`EULEN_BACKEND_ARCHITECTURE.md` §18.2** | Previously collapsed both into one pool | **Realigned to two pools, 2026-08-21** |

No other document required an edit, and none was made to one.

**That mismatch was closed on 2026-09-27.** `economics/` now models the web-search pool as its own pair of buckets beside the general pool and the overage ledger (`economics/eulen_economics/buckets.py`), at the decided caps, and §18.1's worst-case bound includes it; §33.2 item 9 is closed. The per-tier COGS ceilings were re-derived accordingly.

**One further statement was too pessimistic as written**, unrelated to the pool question, and has now been corrected: `EULEN_UX_BLUEPRINT.md` §12.7's "no Arabic-language academic source with genuine public API access was found" is narrowed to the §10.7.1 position — DOAJ and OpenAlex both expose free, key-less Arabic-language filtering, so Arabic academic grounding is reachable; what remains unreachable is an Arabic-*specialist* index without a negotiated licence.

**The frontend component constraint is stale by the founder decision of 2026-12-04**, given in `eulen-frontend` and recorded there in `FRONTEND_TECH_STACK.md` §2, §3.3 and §9.1. Eulen's web components are its own: React components built in the frontend repository on Base UI (`@base-ui/react`, the only headless primitive layer, used wherever a component needs focus, keyboard, ARIA or positioning behaviour) and plain elements where none is needed, styled with plain CSS over CSS custom-property design tokens. Native HTML elements are used wherever they carry the right semantics; Base UI itself renders native elements. shadcn/ui is not installed: its official registry remains a source a component may be generated or ported from, and a generated shadcn/ui component may replace a hand-built one only when it demonstrably achieves equivalent visual, sensory and experiential quality. Tailwind CSS is not used. TypeScript and Vite are unchanged, and so is the one consequence this backend draws from §4.12: every capability is exposed through the HTTP/SSE API (§1, §26). No backend behaviour changes.

| Document | Says | Status |
|---|---|---|
| `AIMWARE_CONCEPT.md` §4.13 | "**shadcn/ui** as the exclusive component library — **no native/raw HTML elements**; every UI element is a customized shadcn/ui component" | **Stale — superseded 2026-12-04.** The founders' text is left as written; the supersession is recorded in `AIMWARE_CONCEPT.provenance.md` |
| `AIMWARE_CONCEPT.md` §4.12 | Stage 1: "TypeScript + Vite + shadcn/ui" | **Stale in "shadcn/ui" only** — same record |
| `EULEN_BACKEND_ARCHITECTURE.md` §1 (platform scope), §10.4 | Restate the stage-1 stack and the shadcn/ui-exclusivity constraint | Marked superseded in place, 2026-12-04 |
| `EULEN_REPO_RESEARCH_SYNTHESIS.md` §2.1, §4.4; `docs/evaluations/diligence/GROUP4_PDFCN_OPENDATALOADER.md` §3.2 | Assess frontend packages against the shadcn/ui-exclusivity constraint | Stale as a criterion; the evidence on each package stands — unchanged |

### 32.83 Hosted reranking is charged to the action that asked for it — *superseding 2026-10-14's platform-borne decision*
**Superseded decision (founder, 2026-10-14).** Hosted cross-encoder reranking was platform-borne compute in §18.9 Group C, never charged to the student.
**Superseding decision (founder, 2026-10-15).** Reranking is metered, attributed, recorded and reconciled like every other call a student's request causes, with no missing or duplicate charge.
**Evidence that prompted it.** The paired Deep Research pilot (run 38659510195) reconciled every generation and embedding receipt to a ledger line on the run's reservation, but its 57 hosted rerank receipts reached only the platform cost stream, with no line on any student's reservation.
**Implementation.** `Reranker.rerank` takes the caller's `charge`; each rung that holds a request (book library, personal material, academic, paper passages, web search) binds it to the request's action through `knowledge.charging.charger`, which charges the student's reservation and falls back to Eulen's record only where the request has none. Each billed provider receipt, including each billed retry attempt, is charged exactly once, to the action or to Eulen, never both. A route with no per-token price (a self-hosted server) charges nobody. Covered by `tests/eulen/knowledge/test_rerank.py` and, against the real ledger, `tests/eulen/knowledge/test_visual_page_source.py`.
**Recorded rather than deleted** so the reversal is legible to a later reader.
**Governs.** §10.5, §18.9, §25.2.

### 32.84 §9.4's purpose enum admits a member by rule; `deep_research_round` is the first
**Decision.** §9.4's `purpose` enum stays closed, but its size is not fixed at twelve: a member is admitted when the five conditions §9.4 lists hold and are recorded here before the code ships. `deep_research_round` is admitted under it. **[DECIDED — founder, 2026-10-17]**
**Why a rule rather than a one-off exception.** "Closed at twelve" answered §32.72's question — development spend is not a kind of request-path call — and it still refuses members for that. It was never a finding that every request-path call was already correctly named. A call recorded under a neighbour's purpose cannot be separated in §25.2's ledger afterwards, which is why the enum was declared in full at Phase 5. The rule keeps the enum closed against drift and lets a genuine misclassification be corrected on purpose, with a record.
**Why `deep_research_round` qualifies.** A run's research batches — the tool-calling rounds of §12.3, most of a run's model calls — were recorded as `deep_research_plan`, so the ledger could not tell what a run planned from what it researched. It is a request-path call that creates a generation row (1); no existing member describes it (2); it lands expand-only in migration 0038, and rows written before it keep `deep_research_plan` because nothing in them tells a plan from a round reliably (3); its rung is still the student's dial (§9.5) and its charge is unchanged (4); the purpose-pinning test and the tests that script a round move with it (5).
**Not changed.** §32.72 stands: Group D spend remains on `activity`, and `ComputePurpose` remains separate and creates no generation row.
**Governs.** §9.4, §12.3, §25.2, §30.4.

### 32.85 An uploaded PDF's hidden text is kept
**Decision.** An uploaded PDF is not filtered for hidden text. White text, invisible text (text render mode 3), a one-point font, a layer the document switches off and text under a rectangle are all indexed like the rest of the page. **[DECIDED — founder, 2026-10-17, taking §32.81's standard to uploads: content is not discarded unless its exclusion is justified with high confidence, and ambiguity biases toward retention. §32.81 is scoped to web HTML and said nothing of PDFs.]**
**Evidence.** Against `opendataloader-pdf`'s hidden-text rule (contrast of the fill against its surround below 1.2, under 1% of pixels drawn), measured over 11 real PDFs and 476,929 characters: 285 characters flagged, 0 of them hidden. A font-size rule flagged every character of 5 of the 11; a glyph-height rule flagged 555 dashes and underscores in one. Text render mode 3 is how a scanner's OCR layer is written, so a rule that removed it would remove the text of every searchable scan. Render-mode-3 characters, optional-content groups and off-page text are 0 of 577,836 in the sample; Eulen already ignores text outside the page. All five kinds are in the text layer the parser is handed (`test_pipeline.py`), and all five reach the chunks through the real pipeline on every machine: a line under a filled rectangle reached them locally and not in CI (run 38984504359) until §32.91 put back what the layout model drops.
**Constraint.** Hidden text is not a trust boundary the pipeline can draw. It reaches the model fenced as untrusted data like every other passage (§21.3, `passages.defang`, §10.12).
**Ruled out.** (a) *Flagging it* (`hidden_content` on the chunk) — needs a retrieval-boundary rule no document defines and a detector with measured precision. (b) *Removing only the unambiguous kinds* — optional-content-off and sub-point text have no observed case to remove, and a deletion path is code that outlives the evidence for it.
**Reopened by** a measured instance of hidden text in an uploaded PDF that carried an instruction, or a detector with measured precision on real uploads. The regression test fails if a filter is added.
**Governs.** §7.6, §21.6.

### 32.86 A page the parser could not read is read by OCR, or the file is refused
**Decision.** A page of a born-digital PDF that the structural parser failed on, or whose text maps to no Unicode, is read by the OCR engine like a scanned page. Where no engine is configured, or OCR returns nothing for the page too, the ingest ends `parse_failed` with the page numbers in the log. A document is never indexed one page short. **[DECIDED — founder, 2026-10-17.]**
**Defects.** (1) Docling answers `PARTIAL_SUCCESS` when a stage raises, a page cannot be parsed, or a document timeout fires; it drops those pages and re-adds each to `document.pages` empty and zero-sized. Eulen kept the pages that parsed and the error strings, which nothing read: no `ParsedPage`, no chunk, no flag (§10.3.3: never dropped silently at parse time). Reproduced against the real pipeline with one stage made to raise; a stage fails every page it was handed together, so pages batched with the target are lost with it. (2) A composite (`Type0`) font with no `/ToUnicode` and no CJK collection ties its glyph ids to nothing; `docling-parse`, PDFium and `pypdf` each answer the glyph id as a code point, which in a Latin font is a printable letter. "Cell Structure and Function" read `&HOO 6WUXFWXUH DQG )XQFWLRQ` with a replacement ratio of 0.0, script coverage 1.0 and 455 printable characters, so no gate objected. Reproduced with a Chrome-printed PDF and its `/ToUnicode` removed, Latin and Arabic.
**Implementation.** `ParsedDocument.unread_pages` names the pages Docling did not finish (an `ErrorItem` that carries the page, or an expected page missing from `result.pages`). `Pipeline._paged` reads them with the scanned pages in one OCR pass, inside the hold already taken (`billing_bound` counts every page). `branch._unmapped_fonts` counts a character in such a font as a replacement character, so the existing §10.3.3 gate-1 threshold (0.3) applies unchanged. Docling's error text is no longer forwarded: only its category and page. `ParsedDocument.warnings` is logged once per document, and a refusal's reason is logged.
**Measured.** The rule flags no page of two real OpenStax textbooks (415 and 945 pages; their composite fonts all carry `/ToUnicode`, so the old explanation that Prince omits it was wrong and is corrected) and adds under 7% to the branch's time on them (one run each). The 17 composite fonts in 11 other PDFs all carry one.
**Ruled out.** Keeping the surviving pages and recording the gaps in a column on `corpus_documents` (a document the student could not be told was incomplete); refusing every partial parse (one bad page would reject a book). What §32.92 adds is a different thing - a record of every page, which does not replace reading the failed ones.
**Closed by §32.92.** A page that is empty after OCR for a reason other than failure used to have no flag, because flags ride on chunks and an empty page has none. Its page record carries `sparse_page`.
**Governs.** §10.3.2, §10.3.3, §32.37.

### 32.87 A footnote is content
**Decision.** A footnote is chunked like body text. Running heads and footers are still page furniture. **[DECIDED — founder, 2026-10-17: §10.3.1's "page furniture" does not name footnotes and its "core academic content" includes them.]**
**Evidence.** The Azure path kept footnotes as text and the Docling path discarded them, so one corpus treated the same content two ways by engine. Four arXiv papers read through Docling labelled 24 footnotes, at least a dozen of them quotable facts (a derivation, the hardware a figure was measured on, hyperparameter values, source URLs); a discarded one can be neither retrieved nor cited (§10.12). The rest were affiliations.
**Implementation.** Docling puts a line in its margin layer by where on the page it stands. One found there on more than one page, its numbers aside, is a running head; one found on a single page, such as an exam's date or the source under a chart, is content (`structural._items`).
**Accepted consequence.** Affiliation lines are indexed.
**Governs.** §10.3.1, §10.4.

### 32.88 The acceptance harness derives no Arabic truth from `pdfplumber`
**Decision.** A bake-off case in Arabic carries a transcription; `CaseSet.validate` refuses one without, and `ground_truth` raises rather than derive it. Left-to-right born-digital PDFs still take their truth from `pdfplumber`'s output, as §10.3.4 and §33.1 item 1 name. **[DECIDED — founder, 2026-10-17.]**
**Evidence.** `pdfplumber` lays characters out by x position, so an Arabic line comes back in visual order and in presentation forms: against it a correct engine scored 0.073 and a reversed one 0.080 on a Chrome-printed Arabic page, which inverts the ranking the gate exists to produce. `docling-parse` text lines read 8 of 8 paragraphs verbatim. The gate that ran (2026-09-30, `acceptance-v1`) is unaffected: all 86 cases carry transcribed truth. Only the planned ~10 digital Arabic PDFs would have reached the derivation.
**Ruled out.** Deriving Arabic truth from `docling-parse` (a deviation from the named harness, tying the truth to the reader under test); replacing `pdfplumber` everywhere (shifts English scores against recorded numbers).
**Governs.** §10.3.4, §33.1 item 1.

### 32.89 Docling's models are fetched at build and loaded at start
**Decision.** The layout and table models are downloaded into the image at build time, into `DOCLING_ARTIFACTS_PATH`, and the process that ingests uploads loads them at start instead of on the first document. **[DECIDED — founder, 2026-10-17.]**
**Evidence.** Measured with the models on disk, the first parse in a process takes 5.8 s and every later one 1.4 s (4.5 s building the pipeline). With an empty cache it is 59.9 s and a 506 MB download from huggingface.co, on every fresh container, at the moment a student's upload arrives, and a Hugging Face outage fails every PDF ingestion. Prefetching only the two models the pipeline loads is 669 MB (the layout model ships an ONNX variant too) and was verified by parsing a PDF offline (`HF_HUB_OFFLINE=1`) against an empty Hugging Face cache.
**Implementation.** `python -m eulen.knowledge.ingestion.structural` is the build step, run from `nixpacks.toml` for a service that sets `DOCLING_ARTIFACTS_PATH` and by no other (`OPERATIONS.md`). `worker-long-running` starts the warm-up on a thread at boot, never awaited, for the child process that keeps the models (§32.147), so a failed download is a warning and not a worker that stops serving Deep Research and exports. Not the other workers (~1.3 GB resident for work they never receive). The `ingest` batch loads them at the first document it has found it must read (`batch.WarmUp`), never for an absent, empty or fully unchanged manifest, so its empty run (§10.1.1) still needs no network; at most three attempts per run, and a failure is counted in the report and never stops it.
**Governs.** §30.1, §32.1, §32.44.

### 32.90 Eulen's own licence is proprietary
**Decision.** The repository carries a root `LICENSE` reading "Copyright (c) 2026 Aimware Labs. All rights reserved." and `pyproject.toml` declares `license = "LicenseRef-Proprietary"`, `license-files = ["LICENSE"]` and the `Private :: Do Not Upload` classifier, which makes PyPI refuse the package. **[DECIDED — founder, 2026-10-17.]**
**Evidence.** Neither existed, and no document stated the licence of Eulen's own code. The built wheel's metadata carries `License-Expression: LicenseRef-Proprietary` and the `LICENSE` file. The third-party register (§28) is about what Eulen depends on and is unchanged.
**Governs.** §28.

### 32.91 The text layer is the guarantee: a table's cells and any line the layout model drops are kept
**Decision.** Whatever Docling's layout model does with a page, every table cell and every line of the PDF's text layer of at least twelve letters or digits ends up in the parse. **[DERIVED from §32.81 and §32.85 (content is not discarded on a model's say-so; ambiguity biases toward retention), taking no decision the founders had not made. Two defects found while closing the covered-text finding, 2026-10-17.]**
**Defects.** (1) *Tables.* A Docling `TableItem` has no `.text`, and `structural._blocks` kept only items with text, so every table of every PDF, DOCX and PPTX was parsed, labelled, and contributed nothing: a BERT paper's eight tables reached the blocks as captions only. The test that existed fed it a fake table that had a `.text`. (2) *Pictures.* The layout model reads a filled shape behind or over a paragraph as a picture and assigns none of its text to an item: six lines of prose and one grey rectangle left none of the six in the parse, with no error. The prediction is borderline (a 0.458-confidence "form" cluster spans the lines in the test page), so identical bytes parse whole on one CPU and empty on another, which is why the hidden-text pin passed locally and failed in CI.
**Implementation.** `_table_text` writes a table as its rows (cells joined by ` | `; a merged cell once). `_recover` reads the text layer through docling-parse, the backend Docling reads with, compares each line by its letters and digits alone (hyphenation and re-flow are not loss) against everything the parse holds on that page (its margin layer, list numbers and formulas included), reads each line through Docling's own clean-up first, so that Arabic stored in joined letter shapes is met as plain letters, and adds each run of absent lines after the page's blocks as a paragraph with its own rectangle, counted in `ParsedPage.recovered_characters` and named in the parse warnings. Pages Docling failed on are left to OCR (§32.86). A layer that cannot be read is named in a warning.
**Measured.** On four real papers the reconciliation adds 0.3-1.0% of their characters (margin stamps, a few reference lines, text inside figures) and costs 6-7% of conversion time (0.25 s a page); the recovered rectangle lands on PDFium's rendering at all four rotations. Four filled-box pages through the real model keep all their lines; disabling `_recover` fails six tests.
**Accepted consequence.** Text inside a figure of at least twelve letters is indexed, which Docling's design excludes. The alternative is to lose whole pages whenever the model misreads a shaded box, which no figure label is worth.
**Governs.** §10.3.1, §10.4, §32.12.

### 32.92 Every page of a document has a record, whether or not it yielded a chunk
**Decision.** `corpus_document_pages` holds one row for every page of a paginated document - character count, the quality flags its gates gave it, whether OCR read it, how many characters were recovered from the text layer - written in the transaction that writes its chunks and replaced by a re-read. **[DECIDED — founder instruction, 2026-10-17: persist page-level status independently of chunks, with a migration and regression tests.]**
**Defect.** §10.3.3's flags live on `corpus_chunks.quality_flags`. A page that read as nothing - a blank scan, a page OCR returned no text for, a page the parse never mentioned - yields no chunk, so `sparse_page` was never written for it and the page was absent from every record the corpus keeps; code comments said such pages "are flagged", and `chunk()` of two empty pages is `()`.
**Implementation.** Migration 0040 (expand-only; no backfill - a document ingested earlier has no rows, which means *not recorded*, never *no pages*). `pages.page_records` covers the pages the parser returned and every number to the source's page count, computed by the same gate as a chunk's flags so a page and its chunks never disagree. `lifecycle.purge` removes the rows with the document; the account archive lists the table as derived (§25.4). Nothing reads the rows at retrieval, so ranking does not change: a flag on a chunk still costs it `QUALITY_FLAG_PENALTY`, a row here costs nothing.
**Governs.** §10.3.3, §10.4, §32.37.

### 32.93 The emission order is the cache order — the blocks that change every turn go behind the history
**Decision.** Every block whose bytes change from one turn to the next is emitted after the conversation history: the student snapshot (which carries §11.5's per-message ranking), the turn's own instant (§14.2), and the retrieved passages, in that order. Everything byte-stable for a given student stays in front of it. The order is region A → catalog → region C history → B1 snapshot → the turn's instant → B2 passages → the question. **[ARCHITECTURE — 2026-10-17; corrects §8.2's B1 row and §8.2.1's stated order, on the measurements in `docs/evaluations/vellum/EVALUATION.md` §F1 and §F2. Not a reopening of §32.29, whose rule this applies at a boundary it had missed.]**
**Constraint.** §32.29's rule — per-turn-varying content must sit after the stable prefix — applies at every boundary, and §8.2's B1 row asserted the opposite of it for a block carrying a per-message ranking: measured over the memory gold set's 144 consecutive turn pairs at stores of 30 and 200 facts, region B was byte-identical between consecutive turns in **0 of 144** pairs at both sizes, with a mean shared leading text of 73.2 tokens of a 362-token block at 30 facts (`docs/evaluations/vellum/EVALUATION.md` §F1 proof 1). A prefix is reused only up to the first changed byte and in whole 1,024-token blocks (§33.1 item 4), so a snapshot in front of the history made the whole conversation uncached on every turn for any student with a store; moving it behind the history cached 65.26% of prompt tokens against 0% and cut input cost 48.95% on the same pairs (§F1 proof 2). The instant exists because no path gave the model a date at all, while §14.2's deadline-driven prep is `[DECIDED]` and a model that cannot count the days to a deadline cannot build toward it (§F2); it changes on every turn, so the same rule decides its position.
**Ruled out.** (a) *The instant behind the passages* — §8.2.1's measured property is B2's adjacency to the question it was retrieved to answer, and a block that changes every turn would then sit between the two; nothing was measured about what may follow the passages, so the clock goes in front of them rather than behind. (b) *The instant folded into the snapshot's message* — the snapshot is re-emitted only when its memory changes, so a date carried there would either go out stale or force a re-emission on every turn. (c) *Moving the profile lines but not the memory they are emitted beside* — the two share one message, and separating them would cost a second message and a second boundary for no measured gain.
**Not adopted.** Vellum's per-message frozen block, which stores each turn's rendered memory text on that turn's own user message and keeps it there byte-identical (`docs/evaluations/vellum/EVALUATION.md` §F1 placement C): it needs a schema addition and per-message storage, and it was not the placement this implementation took.
**Accepted consequence.** The profile lines move behind the history with the memory they are emitted beside, so a turn's first message is region A, the catalog and its own question. §8.2.1's quality A/B varied the *passages'* position and ran with a profile-only snapshot — the stable case (`docs/evaluations/vellum/EVALUATION.md` §F1 proof 4) — so what it measures non-inferior is that move, and the property it protects, B2 adjacent to the question, is untouched by both changes here.
**Governs.** §8.2, §8.2.1, §8.4, §14.2, §21.3.

### 32.94 A generation that did not finish: what it is called, who pays, what the client is told
**Decision.** Four outcomes, one rule each. **[DECIDED — founder, 2026-10-17, choosing between three branches that had each implemented them differently: `fix/deepseek-harness-findings`, `fix/deepseek-harness-findings-b` and `worktree-sync-vellum-evaluation`]**
1. **Empty** — no answer text (whitespace alone counts as none) and no tool call. Every caller refuses it (`client.answered`, `EmptyResponseError`); a chat turn fails with `empty_response`, the hold is released, and the call is filed as Eulen's at the provider's own counts (§18.9 Group B, `failed_action`).
2. **Cut off in a chat turn** — `finish_reason` `length`. The answer the student already read is kept and stored, the generation is `truncated`, the stream ends on `output_truncated` instead of `done`, and the hold **settles** at what was generated (§18.5) — the student's cost, not an absorbed one (§18.9). A `truncated` generation is an answered one wherever that is the question (`chat.models.ANSWERED`: follow-up jobs, the streak, §25.3's ratios, a late reattachment).
3. **Cut off at an agent call site** — a Council take, review or synthesis, the Deep Research report, the monitoring digest, the tool loop's final answer, §10.12's corrective regeneration. **Refused** (`answer_of`, `TruncatedCompletionError`): nobody has read it yet, and a deliverable that stops mid-sentence is not delivered. The step fails and the hold is released.
4. **Refused by the provider for its own reasons** — spending limit, context overflow, a malformed request, a credential. The client is told `provider_unavailable`; the refusal's kind, status and the provider's request id go to the log (`failure_facts`) and its class to `generations.failure_cause` (`failure_of`). No `context_overflow` client code: §8's budget keeps a prompt far inside the measured 1,048,576-token window (`eval/inference/route_window.json`), and a code for a state the product prevents is surface without a user.
**Ruled out.** (a) A failed, released chat turn on a `length` stop (`answer_truncated`) — the student keeps reading an answer the record would call a failure, and pays nothing for one they received. (b) A non-terminal `truncated` stream event followed by `done` — a second event kind for one fact the terminal event already carries. (c) Storing a cut-off agent deliverable as complete — today's behaviour before this record.
**Governs.** §9.3, §10.12, §12, §13, §14, §18.5, §18.9, §20.5, §25.3, §26.3.

### 32.95 Dependencies are audited and licence-checked by tool, and what was accepted on 2026-10-18
**Decision.** (1) `ci.yml`'s `audit` job audits two sets against OSV with `pip-audit --strict`: the **deployed set** — base plus `ingest`, the two installs `Procfile` names — with no exceptions at all, and **every group**, with two exceptions, each with a reason and a review date *(both resolved on 2026-11-16 — `ragas` moved to 0.4.4 and `diskcache` was excluded from resolution; the exceptions in force are `ci.yml`'s, §32.119)*. (2) `tools/licences.py` is §28's standing check as a gate over the metadata of the installed environment, run in the `Lint` job. (3) The founders accepted `mutagen` (GPL-2.0-or-later) as hosted-only with the `pi-heif` row's reopen trigger, accepted the weak-copyleft packages in §28 one entry each, and excluded the NVIDIA CUDA wheels. **[(1) and (2) ARCHITECTURE; (3) DECIDED — founders, 2026-10-18, on the evidence below. Not a reopening of anything in §28.]**
**Evidence.** On `uv.lock` at `main` da18230, the deployed set is 196 pins and audits clean in both advisory sources. They disagree elsewhere: PyPI's feed did not carry PYSEC-2026-4243 (Mako 1.4.1, published 2026-10-15) that OSV reports for the same pin, and it cannot audit `torch 2.14.1+cpu` at all ("not found on PyPI") — skipped silently without `--strict`, a failure with it. Mako's only dependent is Alembic and the advisory concerns a Windows drive-letter URI, so exploitability here is low, but the deployed set carries no exceptions, so the pin moved to 1.4.3. Licences: before any entry, the gate reported 17 of 286 installed distributions — five whose metadata it cannot read (`ragas`, `rerankers` and `tiktoken` carry their whole licence text as the `License` field, `pypdfium2` lists names, `bibtexparser` says "LGPLv3 or BSD") and twelve outside the permissive set. It also surfaced one wrong claim: `bibtexparser` was recorded as MIT, which neither of its texts is. Evaluating all 292 locked pins from PyPI's metadata matched every entry and left none stale; two pins (`azure-core`, `mypy-extensions`, both MIT) read as unresolvable there only because PyPI's JSON omits a `License-Expression` their wheels carry, which is why the gate reads installed metadata.
**Implementation.** The gate resolves each distribution's licence from its `License-Expression`, then its classifiers (read as `AND`, the conservative reading), then a short `License` field; anything else needs a `Verified` entry saying which file was read. `OR` is the licensee's choice, so a dual licence with a permissive side passes with no entry. An `Accepted` entry pins the exact licence the metadata resolves to, so a relicensing fails. AGPL, SSPL and proprietary licences are refused outright. `tools/unused_code.py` is its model: a stale entry fails.
**Ruled out.** (a) PyPI's feed as the audit source. (b) `pip-licenses --allow-only`: it reads a multi-licence package as requiring all of its licences, so it cannot express the choice `tld` and `pyphen` offer. (c) MPL-2.0 as an allowed family, which would pass the next MPL-2.0 dependency unread.
**Governs.** §28, §29.1, §29.2.

### 32.96 The dead-code rule reaches a method by the type of its receiver, and the live-provider reproduction runs in CI
**Superseded in part by §32.148** (founder, 2026-12-25): the live-provider reproduction of (2) has a workflow of its own that a person starts, and no longer runs on a push.
**Decision.** (1) A method or a property is unused unless some access `obj.name` written in the scanned roots reaches it: `obj`'s type is related to the class by inheritance in either direction or satisfies a `Protocol` it is called through; or `obj`'s type is not known at all, in which case the name counts as reached for every class (a dependency's attribute slot, `getattr` or an explicit `Any` can hold this repository's objects); or `obj` is typed as a class whose sources cannot be analysed, in which case the name counts as reached only for classes with an unresolved base — the subclass of the unanalyzable dependency that overrides it. A variable, a parameter, a third-party object's attribute or a method of another class with the same spelling no longer counts. (2) `tests/eulen/inference/test_live_provider.py` — §32.10's reproduction — runs in CI, taking `INFERENCE_BASE_URL`, `INFERENCE_API_KEY` and `INFERENCE_MODEL` from the repository's secrets. **[ARCHITECTURE — 2026-10-18; applies `AGENTS.md` §8.9 and §29.3, and decides nothing the founders had not.]**
**Evidence.** Vulture matches by spelling, and the first typed rule still name-matched every third-party read: `mypy`'s own `info.names` concealed `DependencyRegistry.names`, an `httpx` `response.url` concealed `Collector.url`, and a score more. Following the third party (`follow_imports = silent`) retired that class of error: thirty-eight thousand root-level accesses resolve to real classes, and the previously concealed members turned out to be live through typed call sites or genuinely dead — `Mailpit.clear`/`count` had no caller anywhere and were deleted. What the rule could not resolve it reported honestly: `DependencyRegistry.names` and `clear`, `DisposableDomainRepository.count` and the rest are named observation seams with their readers cited. A regression project pins each boundary — a same-named method of another class, a variable, inheritance both ways, a satisfied and an unsatisfied `Protocol`, a framework override, an unanalyzable-base override, a dependency slot read, `getattr`, an untyped receiver, and an access buried in a payload dict — and substituting name matching for any rule fails it. The live-provider module had skipped in every CI run because nothing exported its three variables, and a skipped reproduction reads as a passed one.
**Implementation.** `tools/member_reach.py` builds the four scanned roots with `mypy`, the third party followed quietly (about five minutes per run), and reads the receiver type of every attribute access written in those roots — a third-party package is followed for the types it gives *our* expressions, not so its own reads reach across. The run is not incremental on purpose: a mypy cache-hit module is never rechecked, so `result.types` comes back empty for every cached module (measured), and a silent analysis that loses its evidence is worse than a slow one. An override of a method defined outside the roots is called by its framework and needs no entry. CI's `Inference provider` step exports the three secrets or stops the run by name; under `CI` the module fails where it would skip, including on a 402.
**Ruled out.** (a) Name matching as vulture does it — any spelling conceals every same-named definition. (b) Treating a third-party chain's attributes as never a repository method without following imports: `app.state.database` is a `Database`, stored there by `create_app`, so a dependency's slot can hold this repository's objects and such reads stay name-matched. (c) The mypy cache for speed, after measuring that it empties the type map. (d) A skip for the live module in CI, which is what it did.
**Governs.** §8.9 of `AGENTS.md`, §29.2, §29.3, §32.10.

---

### 32.97 The lexeme statistics that weigh match strength are the shared corpus's, never a student's files
**Decision.** `corpus_lexeme_frequencies` and `corpus_lexeme_totals` count only chunks of documents with no `owner_user_id` — books, cached pages, papers a rung fetched. A student's upload or imported reference is lexed and ranked by match strength like any chunk, against those shared weights, and never feeds them: `corpus.add_chunk` counts a chunk in, `corpus.retire_chunk_lexemes` counts it out, `corpus.relex` does both when a document's language is corrected, and migration 0043 backfills, all by the same test. **[DECIDED — founders, 2026-10-18]**
**Constraint.** Every query's `match_strength` reads these weights, and the relevance floor's fall-through to the academic and web rungs is something a student can observe. Counts that private material fed would let one student tune queries against their own uploads to learn whether a rare word — a name, an identifier — appears in someone else's files, and let anyone lower a word's weight for every student by uploading it repeatedly (raised by a security review of the merged F1).
**Evidence.** The 0.42 floor (§10.11, `eval/launch/relevance_floor.json`) was measured on the books of the gold set alone, all without an owner, so the statistics now describe the corpus the floor was calibrated on and no measured number moves. `owner_user_id` is never rewritten after a document is written, so counting in and out cannot disagree for the life of a chunk.
**Ruled out.** (a) Statistics over every chunk, as first merged — the side channel and the cross-student influence above. (b) Shared statistics plus per-student counts, so a student's own files also weigh their own queries — closes the channel too, but adds a table and a join to every turn for a refinement nothing measured asks for.
**Governs.** §10.5, §10.11, §32.21.

---

### 32.98 The text route reads source along its own structure and keeps its whitespace; a chunk records the overlap it repeats
**Decision.** (1) On the `TEXT` route a Python file (`text/x-source` uploaded under a `.py` name) is divided at its statements and a Markdown file (`text/markdown`) at its CommonMark blocks: a definition or a fenced block that fits a chunk is one block, and only a longer definition is divided, at its header and its members (`eulen/knowledge/ingestion/source.py`). Every other source, configuration and notebook file is read as blank-line blocks that keep their indentation. (2) Source text is `BlockKind.PREFORMATTED`: the chunker keeps it as exact slices — cut at a line end first, rejoined with nothing added, its first line's indentation kept — while prose keeps the prose rules. (3) `corpus_chunks.carried_characters` records how many of a chunk's leading characters repeat the chunk before it, and the attachment reader removes exactly that. (4) The `cocoindex` package (tree-sitter, 39 languages) is not adopted in-process; it waits on a sandboxed parse process (issue #11). **[(1), (2) ARCHITECTURE — 2026-10-19, adopting `docs/evaluations/cocoindex/EVALUATION.md` F1; (3), (4) DECIDED — founders, 2026-10-19.]**
**Defect.** The route divided every file on blank lines and trimmed each block, so a Python body after a blank line was re-indented to column zero and a YAML key moved to the top level — a different program, a different document — and a function holding a blank line could land in two chunks. The attachment reader removed the overlap by comparing paragraphs, which stopped being true once the carry could be a paragraph's closing words (every boundary read them twice), and the fold put that same carried fragment back into the chunk it came from.
**Evidence.** Reproduced with the shipped code against the evaluation's corpora: 759 of 759 standard-library definitions of at most 1,400 characters whole in one chunk against 716 (94.3 %) on the prose route, and 647 of 647 fenced blocks in CocoIndex's 113 Markdown files against 586 (90.6 %). The Python files reassemble to their exact source, and no Markdown file loses or repeats a word. Python is read by `tokenize`, not `ast`: `ast` took 344 MiB for 4 MiB of source, while `tokenize` read 25 MiB in 3.4 s within 100 MiB. Markdown's inline stage is not run, because it is super-linear (a run of `[` took 6 s at 256 KiB) and boundaries never need it. Structure is read only up to 1 MiB (`MAXIMUM_STRUCTURED_CHARACTERS`): at the 25 MiB upload cap, fenced blocks peaked at 2.1 GB and a one-line statement took 36 s to tokenize. With the bound, every 25 MiB hazard input reads in at most 2.6 s and 295 MiB, inside the route's previous 290 MiB envelope. CocoIndex 1.0.25 aborted the interpreter on a 306-byte Markdown block quote, a nested list and nested YAML (`parser.c:415`), reproduced on Windows. Target and overlap are unchanged, and §10.13's gold set holds no text-route document, so no measured number moves.
**Implementation.** `Pipeline.extract` takes the upload's filename; the `SyntaxAware` capability (`TextParser.parse_text`) receives the syntax and the chunk target. Migration 0044 adds the column (expand-only, default 0, `0 <= carried_characters <= char_length(text)`); `INGESTION_VERSION` 4. A file either reader refuses, or one past the bound, is read as indented source.
**Ruled out.** (a) `ast` for Python, on the memory above. (b) Inline Markdown parsing. (c) Rediscovering the overlap in the reader by matching a suffix against a prefix — text a document says twice, `}` and `pass` above all, is indistinguishable from a repeat. (d) `cocoindex` in the worker process, where one abort ends every job the process holds.
**Governs.** §7.6, §7.7, §10.4, §10.12, §28.

---

### 32.99 Twelve bracket languages are divided where their brackets close, natively; `cocoindex` is not adopted
**Decision.** On the `TEXT` route, C, C++, C#, Rust, Go, Java, Kotlin, Swift, JavaScript, TypeScript, PHP and CSS (17 extensions, chosen by the uploaded name within `text/x-source`) are divided into units at bracket depth: a unit opens at depth zero after a blank line or after a line that closed a statement, and one longer than a chunk is divided one level inside it, to sixteen levels (`eulen/knowledge/ingestion/source.py`, `TextSyntax`'s seven lexical families). Only brackets outside strings and comments count. A file whose brackets do not balance, and every other source type, is read as indented source (§32.98). Issue #11 (the `cocoindex` package behind a sandboxed parse process) is closed as superseded. **[DECIDED — founders, 2026-10-20: implement the native splitter and re-measure the holds, on the evidence below.]**
**Evidence.** Measured with the shipped module against tree-sitter's own trees, the share of units of at most 1,400 characters kept whole in one chunk, across 4,503 units in the twelve languages: **90.9 % → 99.5 %**, against the `cocoindex` 1.0.25 `RecursiveSplitter` at **99.0 %** on the same files. The rate is 99.5 % both on the four languages the lexer was written against (Rust, JavaScript, C, TypeScript; Source 1, Node's bundled npm, Anaconda's C sources) and on the eight held out from it (Go, Java, Kotlin, PHP, C#, Swift from six public projects, C++ and CSS); it trails `cocoindex` only on C# (97.0 % against 99.1 %). Every pattern is possessive and always matches once started, so the scan is linear: at the 1 MiB bound the worst constructed input in each family read within 2.70 s and 101 MiB, where `cocoindex` took up to 107 s and 650 MiB on comparable shapes. The return on #11 was assessed first: its gain over the blank-line read was real, but it reached students only on passage retrieval and citation (an attachment inside the byte budget is reassembled whole), at a High risk tier.
**Ruled out.** (a) `cocoindex` in a sandboxed child process (#11): lower integrity, a 62 MiB native dependency, and a process boundary to own. (b) tree-sitter in-process — through `docling-core`'s already-deployed grammars or any binding: its own Python bindings segfault (exit 139) on the 306-byte Markdown block quote and 270-level YAML that abort `cocoindex`. (c) `pygments`' lexers with the same algorithm: 99.4 %, fifteen times slower, and five hundred third-party regular-expression lexers with a history of ReDoS advisories. (d) An indentation heuristic without division of long units: 93.5 %, and below the blank-line read on Rust and JavaScript. (e) Shell by bracket depth: its blocks are keywords, and it measured 95.9 % against the blank-line read's 96.7 %.
**Governs.** §7.6, §7.7, §10.4, §32.98.

### 32.100 Institutional seat lapse: what ran, what was decided on 2026-10-22, and what had to be answered first — *answered and built, §32.101*
**State on 2026-10-22, before §32.101 — no lapse path existed.** Reported plainly rather than as a plan, because the difference matters to anyone relying on it. The `institution_status` enum carries `lapsed`, and one query honours it: `accounts.institutions.redeem` refuses a key whose institution is `lapsed`. **Nothing ever sets it.** `Institution` carries `created_at` only — no `lapsed_at`, no record of who changed its status or why — and the administrative surface (`billing/admin.py`) offers exactly two operations, `POST /institutions` and `GET /institutions/quote`. Consequence by consequence: (1) **no operation lapses or reinstates an institution**, so a manual, local or cash-paying institution that stops paying is invisible to the backend until a person edits the database by hand, which is also the only reason the refusal branch above is reachable in production. (2) **No per-seat lapse handling exists.** `TransitionReason.SEAT_LAPSED` is declared and never written, so §19.6's "try the student's personal card, else §19.5" is unimplemented in both halves. (3) **The webhook path is institution-blind.** `institutions.stripe_customer_id` is written at provisioning and read nowhere else; `billing/service.py` never consults an institution, so an institution's lump-invoice failure cannot be attributed to it. This is correct for the plan — a lapsed institution's invoice must not touch any student's personal `subscriptions` row — but it means the signal is not merely unhandled, it is unmatched. (4) **An `institutional` subscription never expires.** `INSTITUTIONAL` is an entitled status, entitlement follows status alone, and the redemption transition writes no `current_period_end`; no job sweeps it. A redeemed seat is therefore entitled indefinitely, including past the institution's paid term.

**Decided 2026-10-22.**
- **The lapse authority is the operator surface**, not the institution's own admin account: reinstatement and suspension extend the signed `/internal/v1/admin` surface, on the same reasoning that keeps provisioning operator-only. **[DECIDED — founder, 2026-10-22]**
- **`lapsed` is reversible.** An institution that renews returns to `active`; a returning customer does not need fresh provisioning. **[DECIDED — founder, 2026-10-22]**
- **Already-redeemed seats pause at the seat's own paid-through date, not when the operator acts**; lapsing stops new redemptions immediately. This bound is **not yet satisfiable**: no seat carries a paid-through date today (state item 4). It is recorded as the decision and as the gap that must close before it can be implemented. **[DECIDED — founder, 2026-10-22]**
- **§19.6's saved-card fallback is the chosen direction and is not built.** On lapse the affected student's own card is charged first, and §19.5's pause applies only where no card is on file. **No code, migration, gateway or Stripe change was made for this on 2026-10-22 by founder instruction**, and none should be made without a further go-ahead. **The owner of when this starts is the founder.** Until it is built, the lapse behaviour must be left exactly as recorded above — which is that there is none. **[DECIDED — founder, 2026-10-22, recorded as decided and deliberately unbuilt]** **The go-ahead was given later the same day, with every open decision below answered; the build is §32.101, and ships with the fallback switched off.**

**The review this build needs.** It reaches off-session payment against a student's stored card, an irreversible money movement under SCA on a charge the student did not initiate at that moment, and a disclosure boundary between an institution and its students' billing. That places it in §8.7's critical class — authentication-adjacent, payment-moving, and touching a decided commercial term — so it requires more than an ordinary review: a written consent and SCA design, and multiple layers of validation before it ships.

**Open decisions — the founder's, and none is designed here.** Each must be settled before the build starts. *All five were answered on 2026-10-22; the answers are §32.101's.*
1. **The consent wording at redemption.** What exactly does a student agree to when redeeming a seat, and where is it shown, given that §19.6 already requires the billing-settings surface to be identical for institutional and individual students?
2. **SCA and failed-charge handling.** When the personal card needs authentication on a charge the student is not present for, does the seat pause pending their action, retry, or fall through at once? What does the student see, and how long does the seat hold?
3. **Which seats pause when no card is on file.** Every seat at the institution at once, or only those redeemed and uncovered? Does an unredeemed seat remain issuable after reinstatement?
4. **The review this needs.** Who approves the consent wording and the SCA design, and what evidence must the build present before it ships?
5. **The paid-through date every seat must carry** before "pause at period end" can be implemented at all.

**Governs.** §19.6, §19.2, §19.5, §8.7.

### 32.101 The institutional seat lifecycle: per-seat paid-through, operator lapse and renewal, the personal-card fallback, and an institution's history
**Decision.** A seat stops at its own `institution_seats.paid_through` — stated at provisioning from the contract's term, moved only forward by a renewal, and backfilled for every seat that existed before as its institution's creation plus one year (§19.6's annual subscription, the only reading the record supports). The signed administrative surface (`eulen/billing/admin.py`) is the lapse authority: `POST /internal/v1/admin/institutions/{id}/lapse` stops new redemptions at once and changes nothing else; `POST …/{id}/renew` extends every seat, returns a lapsed institution to `active` and resumes the holders its seats' end had paused (`seat_resumed`); `GET …/{id}` returns the standing, the seats and the history. Provisioning now requires the term end, the operator and their evidence. A scheduled sweep (`sweep_institutional_seats`, every 15 minutes; `eulen/billing/seats.py`) raises a `billing` notification seven days before a seat ends and, at the end, starts §19.6's fallback where it applies or applies §19.5's pause (`seat_lapsed`, dated to the seat's own end). Every operator action and every Stripe report on the institution's own invoice writes an append-only `institution_events` row in the same transaction. **[DECIDED — founder, 2026-10-22]**

**§32.100's open decisions, answered (founder, 2026-10-22).**
1. **Consent.** Explicit opt-in, never inferred from a card on file: `GET /v1/billing/seat-fallback` serves the approved wording — English and MSA, at the version in force (`SEAT_FALLBACK_CONSENT_VERSION` in `eulen/accounts/copy.py`, which records what every version showed: `2026-10-22`, then `2026-11-21` for Arabic-Indic digits, then `2026-12-03` for grouped English prices and the Arabic price's left-to-right mark — the words never changed), no date and no institution name so a renewal does not make it stale, naming the monthly price — and `POST` records the version, the language it was read in, the tier and the price (`seat_fallback_consents`); `DELETE` withdraws it, always. A student with no card on file is sent to Stripe Checkout in setup mode, so the bank's authentication happens while they are present. The fallback charges only while Stripe's monthly price for the seat's tier still equals the consented one. A new version alone asks nobody to agree again: what a consent covers, on `GET` and when charging, is its tier and price (`billing.seats.covers`), never its version; only a `POST` of a version no longer served is refused.
2. **SCA and failure.** One off-session attempt (`payment_behavior=error_if_incomplete`): a decline or an authentication request creates nothing, and the seat pauses at once. A Stripe that cannot be reached is retried for up to 23 hours from the seat's end, then the seat pauses. Every attempt goes under the charge row's idempotency key; a key Stripe itself answered with an error — a 5xx, which it saves and replays, or a key it will not accept again — is retired, and the next attempt first searches the customer's subscriptions for one naming the row and starts one under a new key only if there is none (`seat_fallback_charges.key_generation`). The row is written and committed before Stripe is asked, and a webhook for the subscription it created settles a row the sweep never heard back about — including one recorded as refused, if Stripe reports the subscription live.
3. **Which seats pause.** Each redeemed seat at its own `paid_through`, never all at once; an unredeemed seat cannot be redeemed while its institution is lapsed or past its own date, and becomes redeemable again when a renewal extends it.
4. **The review.** The fallback ships behind `INSTITUTIONAL_CARD_FALLBACK_ENABLED`, off by default; turning it on is the founder's call, on the evidence of this build's regression suite and a Stripe test-mode run. While off, the consent route answers `billing_unavailable`, every notice uses the pause wording, and every seat that ends pauses.
5. **The paid-through date.** Per seat, as above.

**Further decisions of the same day.** The fallback charges the seat's tier at the monthly price. The notice goes seven days ahead, in one of two approved variants. A late renewal after a fallback charge sets that subscription — only one Eulen created as a fallback — to end at its period end; nothing is refunded or prorated, and the seat takes over when it ends. A student already covered by a seat that is still paid for cannot redeem a second key (`seat_already_held`, asked before the key is looked up); one whose seat has run out can (2026-10-23). Withdrawing consent while a fallback is charging ends that fallback at its period end. **Revised 2026-10-23 (founder):** a student paying for a plan of their own is refused a key (`subscription_blocks_redemption`) — superseding the same-day rule that held the seat behind the plan, because a seat over a live card plan is a second plan with the card still charged; the key works once they cancel. A fallback Eulen started is not such a plan: redeeming a new key puts its student on the seat, and the fallback ends at its period end.

**A fallback never replaces other cover, and is ended whenever it stops being needed.** Neither author of a fallback's outcome — the sweep, from Stripe's answer, and the webhook for the subscription it created, asked before identity is recorded — moves a plan the student pays for, or a seat still paid for, onto it (`institutions.covered_otherwise`). The sweep's last pass ends, at its period end, every charged fallback whose seat was renewed past the month it is in (a shorter renewal leaves it running, so no unannounced pause follows), whose student is covered by another plan or seat, or whose consent was withdrawn. The sweep pages by key and stops at a ten-minute budget, so a page of seats it cannot finish never hides the rest.

**The operator surfaces sign the whole request** (founder, 2026-10-22). Provisioning and the lifecycle, the account export and the skill review sign `"<t>.<METHOD> <target>." + body` (`eulen/security/signed_requests.py`) rather than §23.2's body-only material, because their subject is in the path: a captured lapse, renewal or read of one institution, or a read of one export, was a valid request for any other for the rest of its five minutes. Track A's own scheme is unchanged for the feed it publishes; its §23.4 reconciliation read signs the whole request too (founder, 2026-10-25), because a `GET`'s subject is its query. Redemption takes the student's own lock (`accounts.ledger.lock_account`) and claims the seat before it locks the plan row — the order the sweep and a renewal take the same rows in — so two keys submitted at once claim one seat, and a renewal of the same institution cannot wait on a redemption that waits on it.

**A seat and a personal plan stay apart.** Only an account whose plan *is* the seat is ever ended, notified, re-dated or resumed by the seat lifecycle; `subscriptions.personal_plan_in_force` is the one predicate for the line, shared with the checkout refusal. When a personal plan ends — deleted, or moved to a terminal status — while the account still holds a seat that is paid for, the account goes back on the seat (`seat_resumed`) rather than pausing. An event about an institution's own Stripe customer is matched first and never reaches a student's plan, whatever its metadata says; that customer id is unique across institutions and may not be a student's.

**Defects closed.** Nothing wrote `lapsed` (A); no signed lapse or reinstatement (B); no per-seat end or fallback (C); webhooks could not identify an institution (D); a redeemed seat was entitled indefinitely (E); no record of who changed an institution or why (F). Found while building it and closed with it: a seat holder whose personal plan ended was paused although their institution was still paying for their seat; a key whose term had passed could still be redeemed; a paying student who redeemed a key was moved to the seat while their own card kept being billed, until the plan's next event moved them back; a second key could be redeemed by a student already on a seat; personal plans recorded no period end on the pinned API version, where Stripe reports it on the subscription item (`_subscription_period_end`). (`balance_movements` disagreeing with its model on `main` since migration 0046 was found here too, but the fix that landed is #26's: migration 0048's `user_id` index, the model's declaration of 0046's `reservation_id` key, and the table named in the account export's `OUT_OF_SCOPE`.)

**Found in review and closed with it.** A fallback charged while the student bought a plan, redeemed another key or had the seat renewed could become the plan in force while the other kept billing; a short renewal after a late one ended a fallback into an unannounced pause; a 5xx could never be retried past; withdrawing consent did not stop a running fallback; two keys at once burned a seat; ended seats starved behind a page the sweep could not finish; and the operator signature covered neither method nor path — on the account-export and skill-review surfaces too, since they were built.

**Ruled out.** Lapsing or renewing on Stripe's report alone — a failed card is not proof an institution will not pay, a paid invoice does not say which term it bought, and institutional money may not go through Stripe at all. Charging a card the student never agreed to have charged. The annual price, for a charge the student is not present for. Holding a seat for an authentication — Stripe expires an incomplete subscription in 23 hours, and the hold adds a payment-action path and a notice for no measured gain. Refunding a fallback month a late renewal made redundant.

**Not proven here.** No Stripe credential exists in this repository, its `.env` or its CI secrets, so the off-session path is proven against a recorded gateway only — which is why it ships off.

**Governs.** §19.6, §19.5, §19.2, §17.4, §26.2, §4.2.

---

### 32.102 An answer's drawn charts are bounded together, by a constant of their own — *superseded 2026-11-23*

**Superseded by the founders' decision of 2026-11-23 that the server draws every diagram as pictures (§16.4.1.1).** An answer now carries only each diagram's judgment and no drawing at all, so there is no drawn payload left in it to bound, and `MAX_ANSWER_SVG_CHARACTERS` was removed with the `svg` field it bounded. What replaced it: one picture's size is bounded on its own (`MAX_PICTURE_PIXELS`, `MAX_PICTURE_SIDE`, reason `too_large`), a client asks for each diagram's pictures as it shows it, and drawing is bounded per account (`diagram_render_rate_limit_per_hour`). The record below is kept as the decision it was.

**Decision.** The drawings one answer's charts carry are bounded as a group: `inline_diagrams` adds up the characters of every chart SVG it draws and stops drawing when the next would take the answer past `MAX_ANSWER_SVG_CHARACTERS` — 2,000,000 (`eulen/services/diagrams.py`). A chart that would cross the bound is returned with `status="invalid"` and reason `too_large`, shown as its source like any other invalid specification, and adds nothing to the running total, so a later, smaller chart is still drawn. The count is characters of the decoded SVG, taken in the order the fences appear. The constant is `Final` and is **not** derived from `document_content_max_bytes`. **[DECIDED — founders, 2026-10-24: retain the ceiling, keep it independent and immutable, and preserve the greedy, non-consuming degradation.]**
**Constraint.** A single chart is already bounded by its own schema — 200 categories by 20 series — but nothing bounded their sum, so every diagram in a long answer drew at full size. Measured 2026-10-23: ten maximal charts turned a 40-kilobyte answer into 2.6 MB of SVG in one response, against the 2,000,000 characters `MAX_MESSAGE_CHARACTERS` allows the text that produced it (`eulen/chat/schemas.py`). The bound holds the drawn payload to the order of the text it came from.
**Why the constant stands alone.** The two limits govern different resources and have different owners: `document_content_max_bytes` (`config/base.py`) bounds one uploaded or edited document's text and is configuration; this bounds one answer's drawn output and is code. Their values coincide because 2,000,000 is already the domain's number, not because one depends on the other — tying them would move how an answer renders whenever an upload limit was edited.
**Why the degradation is greedy, and why a refused chart consumes nothing.** The failure this answers is a sum, not a single chart, so refusing the answer or skipping every later chart would each cost a student diagrams that would have fitted. Drawing in document order spends the budget on what the answer presents first, and charging nothing for a refused chart means one oversized chart cannot suppress the small one after it.
**Ruled out.** `malformed` or `too_long` as the reason — each would describe a valid chart falsely, and the client writes per-reason copy; `too_large` is additive, since a client that shows every invalid block as its source needs no change (§16.4.1.1). A per-chart ceiling — the defect is the sum. Coupling to `document_content_max_bytes` — different resource, different owner. A different number now — no measurement supports one.
**Reconsideration.** Either finding goes to the founder rather than into code: a student's answer measured crossing 2,000,000 characters of SVG in ordinary use, or the bound changing what a stored answer shows in a way a student reports as a lost diagram. The bound is recomputed on every read and never persisted, so changing it would alter answers already stored.
**Governs.** §16.4.1, §16.4.1.1, §32.70.


### 32.103 The inference provider is retired: DeepSeek for chat, a model gateway for the rest, and provider-driven reasoning levels

**Decision (founder, 2026-11-06/07).** The previous inference provider is retired completely. The chat model is **`deepseek-flash`** served by **DeepSeek directly** (`https://api.deepseek.com`); every other model — text and memory embeddings, transcription, page embeddings and reranking — is served through **OpenRouter as the model gateway** (`MODEL_GATEWAY_*`), which may itself route to the previous provider as one of its upstreams. The text embedder is **`qwen/qwen3-embedding-4b`**, requested at the schema's 1,024 dimensions, because the measured `Qwen/Qwen3-Embedding-0.6B` is not on the gateway. The page embedder and reranker are **`cohere/embed-5-fast`** (2,048 dimensions) and **`cohere/rerank-5-fast`**, selected by desk evaluation and **not enabled until re-evaluated**. PaddleOCR-VL is removed: Azure Document Intelligence is the production OCR engine and needs no replacement.

**Reasoning levels** are the served model's (§9.5): `none`, `low`, `high`, `max` for `deepseek-flash`, default `high`, internal `low`, `none` capped at 16,000 output tokens. One ledger action, `reasoning_message`, carries the level on its ledger lines, turn dimensions and analytics events; saved student levels were reset to the default (migration 0056). There was no production data to preserve.

**Pricing and limits.** DeepSeek is catalogued at its **peak** rates ($0.30 / $0.006 / $1.20 per million input / cached / output). A credit stays $0.001, so the same window buys roughly **three to six times fewer messages**; Mach's and Escape's windows are unchanged, and Idle's were re-sized against its budget the same day (§32.104). Spend-fuse ceilings: DeepSeek $150 a day, the gateway $25 a day. `INFERENCE_MAX_CONCURRENCY` is 400, beneath DeepSeek's documented 2,500 per account.

**What is not yet true, stated so it is not assumed.** The served model's holds and DeepSeek's contract were measured live on 2026-11-09 (§32.108). The Tier 2 judge validation and the memory/corpus embedding decision measured the previous models and are owed re-measurement; the capacity simulation's timing was measured on the previous provider; the 200 MiB audio cap is unproven on the gateway's transcription route.

**Governs.** §1, §3, §9.1, §9.3, §9.5, §10.5, §10.7, §18.5, §18.11, §20.2, §20.4, §26, §27, §31.

### 32.104 Idle's windows are re-sized against its budget, and the economics model measures what the plan pays for

**Decision (founder, 2026-11-07).** At DeepSeek's peak price the average Idle student would cost more than Idle's **$1.00** monthly budget (`eval/economics/REPORT.md` §13). Of the options presented — raise the budget, cheaper default level, bill off-peak, a cheaper Idle model, measure first, or shrink the windows — the founder chose **shrinking the windows, by evidence, keeping the best experience the budget allows**. Idle's general windows move from **123 / 400** to **69 / 225** credits (5 hours / 5 days, the decided 3.25× ratio kept). Mach's and Escape's are unchanged: both already sit inside their budgets.

**How the number was chosen.** The largest 5-day window, in steps of 5 credits, whose population-average plan-covered cost stays under $1.00 in **each of six independent 2,000-student simulated months** (expected usage profile): 225 credits, worst month $0.995. 230 failed one of the six ($1.009). The web-search pool is unchanged.

**The model was corrected first, because two of its gaps decided the answer.**

1. **The budget is compared with what the plan pays for.** The simulator grants every student unlimited overage so it can measure demand, and its "mean cost" included the spend students buy past their windows at the 1.4× overage markup — about half of Idle's. No window can move that figure (a smaller window only moves spend into overage, which `tests/economics/` already asserted), so the budget test now reads `mean_covered_cost_per_user_usd`: spend inside the windows, the same whether a blocked student buys overage or stops.
2. **A message carries its auxiliary work.** The router, memory and title calls are charged to the message's window (`eulen/accounts/events/tinybird.py`) but the model omitted them: about **$0.0032 a message** at peak, over a third of a default message's cost. Shapes are now read from the calibration's own per-call tokens (`economics/eulen_economics/measured.py`), cached tokens priced at the cached rate rather than folded in at the previous provider's quarter.
3. **The actions are the product's levels.** `none`, `low`, `high`, `max`, keyed by the effort the 2026-09-22 calibration sent on the wire; `high` and `max` are measured, `none` and `low` (never sent for an answer then) take the least intensive measured shape as an upper bound. The default `high` carries most messages, and Idle's ceiling now excludes `max` in the simulation as it does in the product.

**What it does to a student.** Expected usage, 2,000 students: Idle's plan-covered cost **$0.97** (Mach $1.64, Escape $2.81). An Idle window holds about **8 default-level messages per 5 hours and 26 per 5 days**, against 79–85 per 5 hours when the windows were set; **41%** of Idle students reach a limit in a month (25% before the re-size). That is the trade the decision accepted; the limit is disclosed and visible as §18.8 requires.

**What is not true yet, stated so it is not assumed.** The token shapes are from an earlier checkpoint of the served model's family on the previous provider, and `none` / `low` are bounds; re-measuring them is hold calibration, which is on hold. The budget holds on the expected profile; under heavy usage Idle's covered cost is $1.03 and in an exam-peak month $1.28, which the monthly average is meant to absorb. The economics package's "sizing constant" was documented as a fully-exhausting student's cost; it counts a month as 4.1 five-day windows where a real one refills 6.2, and the documentation now says so.

**Business objectives recorded, not blocking (founder, 2026-11-08).** Two figures the corrected model surfaces are documented objectives, not conditions on this change: (1) **Mach's expected gross margin is 69.8%** (`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` §4), under REPORT.md §13's 75% target — its plan-covered cost ($1.64) is inside the $2.50 budget, and overage, sold at a 28.6% margin, pulls the blended figure down; (2) **one Deep Research run, assumed at $0.49, costs more than Mach's whole 5-hour window ($0.203)**, so a Mach student's run draws on overage. Both predate this change and stay open as commercial objectives.

**Governs.** §18.1, §18.9, `config/base.py` (`credits_idle_*`), `economics/`.

### 32.105 Interactive workers: five replicas of 100 turns, not two of 200

**Decision (founder go-ahead, 2026-11-07).** `worker-interactive` runs **5 replicas** at **`INTERACTIVE_WORKER_MAX_JOBS` = 100** (was 2 × 200), and Postgres's `max_connections` is raised to **200** before launch.

**Why.** At 400 admitted calls (`INFERENCE_MAX_CONCURRENCY`) two workers of 200 hosted every slot with no headroom, so one replica's crash or restart halved streaming capacity. And the job limit was never what bound a worker: the capacity simulation measured an interactive worker at **85–95% of a core carrying about 100 concurrent streams**, and when workers carried more, admitted calls waited on their own event loops holding leases with nothing at the provider (`eval/launch/capacity_sim/REPORT.md` §4.2, §11.2). Two workers at 200 each would reproduce that failure at 400 slots.

**Options weighed.** *A third replica at 200 jobs* — headroom on paper, but each process would carry ~133 streams, past its measured core. *Higher per-worker limits* — rejected: it is the measured failure, not a saving. *Four replicas at 100* — fits the envelope with no headroom. *Five at 100* (adopted) — every process inside the envelope it was measured in, and any one replica can be lost with all 400 slots still hostable; a turn beyond a worker's 100 waits in the broker for whichever worker frees first. Railway bills used CPU and memory rather than replicas, and Railway's Redis prices no command, so the extra replicas cost an idle process's memory and a poll each; the cost that binds is thirteen Postgres connections a process, which the raised `max_connections` absorbs (143 always-on, 156 with `ingest`, under 185). Horizontal autoscaling is not something Railway offers, so a fixed N+1 is the production-proven shape here.

**Not yet measured.** The simulation's evidence is at 200 slots on two workers; its CI runner has four physical cores and cannot host five workers without contention, so a `stepped` run at 400 slots on a host with a core per process is owed before the topology is called confirmed.

**Governs.** §20.2, §24.2, `OPERATIONS.md` (Railway replicas), `config/base.py` (`interactive_worker_max_jobs`), `tools/capacity_sim/run.py`.

### 32.106 The served model's holds come from the previous record through a declared proxy

**Superseded 2026-11-09 by §32.108:** the served model's own record replaced the proxy, and the proxy was removed.

**Found by the PR gate, 2026-11-08.** With hold calibration on hold, the served model had no record, so every turn held its calls' hard bounds: the 256K context budget at the uncached rate plus the full output cap, for the answer and each auxiliary call. At DeepSeek's prices a default turn held **567 credits plus 471 retained for its post-turn work** — more than every tier's five-hour window, Escape's 627 included. No student on any tier could start a turn. The previous provider's calibration record had kept the holds small, and the hard bounds had never been reached on its prices.

**Decision (engineering, under the founder's 2026-11-08 instruction to resolve failures without further approval).** `deepseek-flash` is held from the measured 2026-11-04 record through a **declared proxy** (`eulen/accounts/pricing/holds.py`, `CALIBRATION_PROXIES`), its levels mapped by the effort that went on the wire: `high` ← the record's Medium dial (sent `high`), `max` ← its High dial (sent `max`), and `none` / `low` ← its Low dial (sent `medium`), the least intensive turn measured and so an upper bound for both. A default turn now holds **34 credits plus 6 retained**, inside Idle's 69. A hold only decides whether a turn may start; settlement charges what the calls cost, so a proxied hold can misjudge admission but never a charge.

**Why a proxy and not a record.** A committed record is a function of its evidence, re-derived byte for byte by `derive --check`; a hand-made record for the served model would be a measurement nobody took. The proxy is code, names the record it reads, and stops being read the moment the served model's own record is committed. The record's configuration still differs from the deployment's, which startup reports (`divergences`) as for any record measured elsewhere, and the re-measurement deferral is unchanged.

**What is not true yet.** The turns are an earlier checkpoint of the served model's family on the previous provider. An Idle student holds 40 of 69 credits for a default turn, so one turn at a time holds credits on Idle; settlement returns most of it within the turn. Measuring the served model (`calibrate=true`, on hold) replaces the proxy.

**Governs.** §18.5, `eulen/accounts/pricing/holds.py`.


### 32.107 The plans become Idle, Plus and Pro, under a strict 49% cost ceiling

**Decision (founder, 2026-11-08).** Mach is renamed **Plus** at $20 a month and Escape **Pro** at $60, Pro's price determined from market research and the plans' 1:3 ratio. Annual billing is two months free ($200, $600). Idle becomes a **one-time** allowance per account, 1M input or 1M output tokens, whichever comes first, then the paywall, tracked as acquisition cost with its own hard cap. **Over any 31 days, one paying student costs at most 49% of the plan's lowest monthly revenue**, in every circumstance. This supersedes `AIMWARE_CONCEPT.md` §4.9.1's names and prices and §32.104's Idle windows.

**How it is enforced.** The windows are sized to fit, from a full start: Plus 225/734 and 37/124, Pro 710/2,308 and 93/305. The guarantee is the gate in `CreditService.reserve` and `top_up`: real cost over the trailing 31 days (charged and absorbed alike), plus the worst case of everything still running, plus this action's worst case, must fit the cap. Purchased credits are outside it, and an action the gate refuses may still be paid from them.

**Cost allocation.** Student usage is charged exactly; OpenRouter's 5.5% purchase fee is inside each gateway model's catalogued rate; card processing and bounded weekly recaps come off the cap; shared bills (Firecrawl, hosted browser, Tinybird, Railway, Postgres, Redis, storage, email, error tracking) contribute a fixed 5% of revenue, which depends on no subscriber count and leaves Eulen absorbing the rest. Book-library OCR, corpus embeddings and general evaluation stay outside, as shared investment.

**Consequences.** Institutional seats are limited to about 10% off, because a seat keeps its plan's windows; a deeper discount is refused. A plan whose Stripe price differs from its configured price is withheld. Evidence, research and the full arithmetic: `EULEN_PLANS_AND_PRICING.md`; `tools.cost_ceiling` reproduces every figure.

**Not yet true at this date; §32.109 settled the message counts and Step 3's new prices.** Message counts rest on token shapes from an earlier checkpoint. Regional pricing, which the affordability evidence argues for, is not built. No live Stripe prices exist for the new amounts.

**Governs.** §18.1, §18.5, §18.9, §19.2, §19.6, `eulen/accounts/cost_ceiling.py`.


### 32.108 Holds predict, and the 31-day ceiling is checked per call

**Found by the investigation of the 2026-11-08 failures** (evidence and method: `eval/reservations/`). Thirty-four tests failed because Deep Research, Council and every absorbed correction were refused. The refusals were correct arithmetic on the wrong quantity. A call's hard bound (its prompt at the context budget, its output cap of 96,000–128,000 tokens) is a safety limit no call has approached: the largest output in 982 recorded answers is 43,790 tokens, and eight real Deep Research runs cost 19–61 credits at DeepSeek's peak price against an opening hold of 425. That limit was being used as the size of a hold, which only ever decided whether work could start. At the previous provider's prices it happened to fit; at DeepSeek's it does not.

**[DECIDED — founder, 2026-11-09]** The founder approved replacing §18.5's hard-bound holds for Deep Research and Council with predictions, and §32.107's mechanism with the check below.

- **A hold is a prediction, everywhere.** A prompt that exists is counted as it is, and output is the 95th percentile of what calls of that purpose and level have written (`eulen/accounts/pricing/call_shapes/`, derived from evidence by `tools.reservation_evidence`); since 2026-11-10 every hold is drawn at the 97th (§32.109). Absorbed corrections are offered on the same prediction. No window, price or context limit changed.
- **The ceiling is checked per call, not per action.** Before any provider call leaves, its own bound is added to what the student has really cost and to everything in flight, under the student's admission lock, and written to `call_exposures` in the same transaction (`CreditService.open_call`). A call that does not fit is not made; a stepped action ends its steps, and a turn fails with `cost_ceiling_reached`. An action worth nothing until a later call is made starts only where that call would still fit — a Council session's reviews (§13.5), a research run's report (§12.5) — and a research run takes each step only while its report would. This replaces a generic 1,076-credit worst case per running message, which at a $9 plan left 38% of the ceiling unusable even one message at a time.
- **Costs the ceiling could not see are now counted:** turns with an open retention, calls that never reported (`unaccounted_credits`), Eulen's lines on actions paid from purchased credits, and top-ups between being granted and landing. A connection lost after the request left is no longer retried invisibly (`client.may_retry`), and is filed at its bound like a timeout.

- **Every billed call clears first, whoever makes it.** A model call clears as it leaves, a web search and a page read through their holds, and an OCR or transcription job through its file's bound. An OpenAlex search was the one billed call charged only afterwards, so a turn or research run near the ceiling could pass it. It now clears at its exact price (`CreditService.open_vendor_call`), and a search that fails stays on the record unless the vendor refused it. An embedding, a rerank and a query's page embedding clear the same way at the most they can cost (`CreditService.open_compute_call`), so there is no unchecked path and no margin kept for one. A text longer than the embedder's context is cut into pieces and pooled, so all of it is read (§32.109).

**Why the guarantee holds.** Every call is cleared at an upper bound on its cost; a call's real cost replaces its bound only when reported, and a call that never reports keeps its bound on the record. So what is spent plus what is committed never exceeds the ceiling at any moment, whatever the order of events. `tests/eulen/accounts/test_call_exposures.py` holds this against a real ledger, with concurrency and random failure sequences.

**What it rests on, measured on the served route on 2026-11-09 (`eval/reservations/RESULTS.md`).** DeepSeek honoured `max_tokens` exactly (16 requests across all four levels, 1.07× allowed), its input count stayed within 1.055× of the estimate up to 262,144 tokens in English, Arabic and mixed text (1.25× allowed), it billed the catalogued peak rate to within 0.03%, and closing a connection stopped the bill, so what the ledger records for a stopped turn is not an undercount. OpenRouter charged below the catalogued embedding rate, which is fee-inclusive by design. One assumption cannot be measured from here: that a `5xx` response is not billed. Only the monthly invoice comparison (`tools.reconcile_invoice`) can show otherwise. A provider charging more than a call's bound is logged at error and appears on the ledger, so the next check sees it.

**Council holds whole sessions, not a sum of its calls.** Adding each call's own 95th percentile came to about 1.9× the costliest of the six measured sessions, because a session's calls do not all run long together, and it kept a Pro student from having two sessions open. `council.py`'s bytes moved for this without what it sends moving, which `reconciled.json` declares and the suite proves.

**Measured on the served model, 2026-12-15.** Turn holds come from `eval/economics/holds_deepseek/` and call shapes and Council's from `eval/reservations/probe/`; the record derives to holds of 13 / 27 / 41 / 66 credits at None / Low / High / Max, with retentions of 6 / 11 / 16 / 41. **Stale in Council's modules by founder decision (2026-12-16):** Council as a mode of Chat (#198, §32.125) changed `agent/council.py`, `agent/deep_research.py` and `agent/findings.py` after this measurement, adding about 440 input tokens of closing-sentence instructions to a default session and always carrying region C; the re-measurement is deferred (`eval/economics/holds/deferred_remeasurement.json`), and a Council session that costs more than its hold is debited the difference (§18.6).

**Not yet true at this date; §32.109 settled both.** Deep Research's predictions still come from eight runs on an earlier checkpoint. Holds drawn from samples this size are exceeded more often than their 95% target out of sample (7 of 72 held-out turns, 9.7%), which costs an occasional extra step and never the ceiling, since no prediction is relied on for it.

**Governs.** §18.1, §18.5, §18.9, §12.5, §13.5, `eulen/accounts/credits.py`, `eulen/inference/metered.py`.


### 32.109 The reservation work closes: what was measured, activated and changed

**Directed by the founder on 2026-11-10** (eight areas, paid runs inside the earlier limits, no merge). Evidence: `eval/reservations/RESULTS.md`, `hold_validation.json`, `activation/`.

**Plans.** Idle, Plus ($9 / $89), Pro ($19 / $179) and Max ($39 / $359), with windows sized so that emptying every one costs 48.81%, 48.93% and 48.98% of the lowest monthly revenue. `Tier.PRO` became `Tier.MAX` and a new `Tier.PRO` sits below it (migration 0059). Annual discounts are 17.59%, 21.49% and 23.29%; their steps are unequal (+3.90, +1.80), which the founder's fixed prices imply and `EULEN_PLANS_AND_PRICING.md` flags.

**Holds are drawn at 97% and judged on what they have not seen.** All 18 scenarios were measured in both languages at all four levels (432 turns). Holding out each whole scenario in turn, 2.78% of turns exceeded their hold at every level, and the 95% interval on the total is 1.6% to 4.8%, inside the 5% target. 95% and 96% each left a level at 5.56%. The holds are 8 / 20 / 18 / 44 credits at None / Low / High / Max. `held_quantile` uses the conformal rank, because a nearest-rank percentile is exceeded by more than its own share of later turns.

**Council holds rest on 72 whole sessions, at every level.** 24 at High and 16 at each other level, over scenarios the earlier sessions never used, with two sessions a provider error broke left out. The hold is the costliest session measured until a level has 66 sessions, so an unseen one is over it about one time in 25 at High and one in 17 elsewhere: 4 of 72 held out. A session over its hold takes a top-up, so this costs an occasional extra step, never the ceiling.

**Deep Research was revalidated on 22 fresh runs on the served checkpoint.** None of 48 predicted steps exceeded the earlier predictions, and holding out each run left 1 of 22 plans and 1 of 26 syntheses over. Predictions now come from these runs: a run cost 5.6 credits at the median and 13.1 at most, before web search.

**Every execution path is under one gate.** Idle's old mechanism is gone: Idle is checked per call against its one-time lifetime allowance like every plan against its 31-day ceiling (`_ceiling_credits`, `_ceiling_start`). Every embedding, rerank and page embedding clears at its bound first (`open_compute_call`), so no margin is kept for an unchecked path.

**Long text is read in full.** A text longer than the embedder's context, or than the gateway's 131,071 characters, is halved at word boundaries until each piece fits, and the pieces' vectors are averaged by length and normalised (`embedding_segments`, `pooled_vector`). A measured 26,000-token piece was read whole. If one piece fails there is no vector, which callers already treat as no vector, and the pieces that were billed are recorded.

**The reranker and page embedder are active, and required beside a gateway.** `cohere/embed-5-fast` beat text retrieval by nDCG@10 +0.179 (+0.125 to +0.235) over 26 documents and 221 queries, in both languages. `cohere/rerank-5-fast` added +0.100 (+0.048 to +0.150) in Arabic and made no measurable difference in English (-0.004, -0.045 to +0.039). English did not meet the non-inferiority rule written beforehand, which 106 pairs cannot resolve. It is active on the founder's directive, and `activation/README.md` says so. CI holds no OCR key, so the 104 pages of 837 with no text layer were left unread and the 9 queries answered only there were not scored.

**A `5xx` goes on the ledger as Eulen's own.** Nothing but the invoice can show whether one is billed. DeepSeek's documents make the usage it returns the billing basis, and a `5xx` returns none. Over 2026-11-10 10:15 to 11:37 UTC, a window with three `5xx`, the balance fell by $2.89 against $2.8903 priced from successful calls, so the three together cost at most about a cent. What that cannot exclude is a charge for the input, so every attempt a `5xx` ends files its input as `FAILED_ACTION`, flagged `estimated`: the ceiling holds whichever way the invoice falls, the student pays for none of it, and `tools.reconcile_invoice` can separate the estimates from reports. No output is filed, so an outage cannot spend a student's ceiling.

**No gateway provider may keep what a student sends.** OpenRouter's default admits providers that store inputs or train on them. Every embedding, page embedding, rerank and transcription now sends `provider.data_collection = deny` (`GATEWAY_DATA_POLICY`). `probe/42825727336` shows that each route validates the field and still answers under it. The audio route reads it only as one form field holding JSON, and ignores the SDK's bracketed encoding. Zero data retention is available on the text embedder and transcription, not on either Cohere model.

**Not yet true at this date; §32.110 built Step 4's Idle policy and confirmed Pro.** The invoice has not confirmed the `5xx` question. The founders have not decided whether Cohere's API terms suit a product serving students (§28): DeepSeek's chat calls go direct and are outside this setting. Stripe prices for the new amounts are created at deployment. Step 4's one-session Idle policy was reserved for discussion and is not built; Idle keeps its 1M-token allowance under the same gate. Regional pricing is not built.

**Governs.** §10.5, §18.1, §18.5, §18.9, §19.2, §28, `eulen/accounts/credits.py`, `eulen/accounts/pricing/holds.py`, `eulen/inference/metered.py`, `eulen/inference/client.py`.


### 32.110 Every cost a student's action may cause is on the record, and Idle is one free session

**Directed by the founder on 2026-11-11** (brief items 2, 4, 5, 7 and 8). Each decision below was taken with the founder before the work it governs. Evidence: `eval/reservations/RESULTS.md` (R19–R26), `eval/reservations/AUDIT.md`, `eval/reservations/COHERE_TERMS.md`.

**[DECIDED — founder, 2026-11-11] A call that may have been billed is recorded at the most it could have cost.** It is flagged `estimated` and filed as Eulen's own (`Attribution.PLATFORM`, `FAILED_ACTION`): it counts against the student's ceiling, the student is never charged for it, and `tools.reconcile_invoice` reports it apart from what providers reported. A call may have been billed when the request left and no answer with its usage came back: a `5xx`, a timeout, a connection lost after sending, or an answer that hid its usage. A refusal (`4xx`, `429`) and a request that never left ran nothing. Where a vendor documents that a failure is free, its documentation decides. Retries are made where Eulen can count them, never out of sight inside an SDK.

| Route | What an unanswered attempt is recorded as | Basis |
|---|---|---|
| Chat (DeepSeek, direct) | A timeout or lost connection: the prompt's bound and the full output cap. A `5xx`: the prompt's bound | §32.108; §32.109 for the `5xx` |
| Text embeddings (gateway) | Each attempt, retries included: its input bound. Clearance covers every attempt (`embedding_attempts`) | OpenRouter: a failed request "may still be charged for the prompt processing cost" |
| Rerank | Each attempt: its bound | As above |
| Page-embedding query | Each attempt, retries included: its bound. Clearance covers every attempt | As above |
| Transcription | Each attempt: the recording's own length. Retried here, three attempts, not in the SDK | As above |
| Document OCR | Each page analysis accepted and never read, or ended by a `5xx`: one page | Undocumented; the SDK's own retries were already off |
| Web search (Brave; Tavily search) | One request | Undocumented |
| Hosted browser | The session's bound, in minutes | Undocumented |
| Firecrawl scrape, agent-task monitoring checks included | Each attempt sent and never answered: the scrape's bound. Retried here, three attempts, not in the SDK | A failure Firecrawl reports returns no document, which it does not bill |
| Tavily extract and map, OpenAlex, Firecrawl's research index | A reported failure: nothing | Documented as free, or never billed |

**[DECIDED — founder, 2026-11-11] Flat monthly bills stay in the 5% share (§32.107).** Servers, database, email, analytics, error tracking, plan base fees and file storage cost the same whatever a student does, so each subscriber contributes a fixed share of revenue; what a student's own action causes is charged per call. **No paid measurement of Deep Research's web search was made**: the founder judged the accounting above sufficient.

**[DECIDED — founder, 2026-11-11] Idle is one free session.** It replaces §32.107's one-time allowance of 1M input or 1M output tokens.

- **The session is one chat turn,** with the files attached to it and the searches its answer makes. The turn's post-turn work (memory, title) takes no hold of its own and rides on it (`FREE_SESSION_ACTIONS`).
- **It is used when a turn is answered, or stopped once its work has begun** (a settled message). A turn that failed on Eulen's or the provider's side was released whole and leaves it unused. So does a turn stopped before any work, which cost nothing.
- **A second turn cannot start beside a running one** (`too_many_actions`): waiting is the remedy, because a failure would leave the session unused.
- **Once it is used, every action that costs anything meets the paywall** (`free_allowance_exhausted`, `403`). Idle may perform only the session's actions, so drafting, flashcard generation and embedding a fact the student wrote are a tier gate (`not_entitled`); a fact keeps ranking on its other arms.
- **One dollar cap holds everything the session costs:** what 500,000 input and 500,000 output tokens cost together at the catalogued chat price, **$0.75** at DeepSeek's peak rate (`idle_lifetime_*`), checked by the same per-call gate as every plan's ceiling, over the account's whole life.
- **The usage response's `free_allowance` is now `{"session_used": bool}`**, in place of its four token fields. The web app reads it on the plans page and the student's own plan page, to say whether the free answer is still unused; the composer learns that the session is over from the refusal (`free_allowance_exhausted`), not from this field.
- **[DECIDED — founder, 2026-11-12] One session per account, ever, and any chat turn uses it.** A turn answered or stopped on a paid plan or an institutional seat uses it exactly as one on Idle does, and what the account cost while subscribed counts against the $0.75 cap: the ledger is whole-life. So a former subscriber gets no new session on returning to Idle — by downgrading, by a failed payment's pause (§19.5 treats the two alike), or by a seat that ended (§19.6) — and meets the paywall at once (`free_allowance_exhausted`). Resuming a plan is their remedy, and nothing they had is lost (§19.5). `chat_turns` and `_ceiling_start` are what make it true; `tests/eulen/accounts/test_cost_ceiling.py` holds it.

**[DECIDED — founder, 2026-11-11] Pro.** Pro has Plus's features, about twice its usage, twice its Deep Research (2 runs per 5 days against 1), and no Council, which stays Max's alone. The founder kept the windows the 49% ceiling sized, 2.27× Plus's, rather than exactly double; both grew 1.40× on 2026-12-15, to 281 / 914 against Plus's 124 / 405. This confirms what §32.109 had set on judgement.

**DeepSeek's invoice is reconciled by hand.** Full automation is not possible. DeepSeek's API serves chat, completions, models, files and `GET /user/balance`, the current balance and nothing else: no usage, spend or invoice endpoint. Its console refused automated access (`403`). A balance cannot be reconciled against a month: it moves with top-ups and grants, and it carries no per-model or per-period figure. So the monthly check stays `tools.reconcile_invoice` with the invoice's figures typed in by a person (OPERATIONS, *Monthly, reconcile every invoice*), and nothing partial was built.

**Cohere's terms were reviewed** (`eval/reservations/COHERE_TERMS.md`). Neither model offers zero data retention, and no published document says which of Cohere's regimes covers traffic forwarded by OpenRouter. The 2022 Terms of Use permit use and third-party sharing of API data with no opt-out, and the Privacy Policy says the products are not intended for minors. Whether these terms suit a product serving students remains a founder decision (§28).

**The hold record was re-measured on 2026-12-15** (§32.109), after `eulen/agent/tasks.py` changed to file a monitoring check's unanswered scrape; the edit changes billing and nothing a model receives.

**Not yet true.**

- **The hold record is stale in `eulen/agent/tasks.py`** by the decision above, until the next authorized measurement.
- **A chat `5xx` files no output** (founder, 2026-11-11). §32.109's measured window bounds it, and only the invoice can confirm it.
- **The book library's own ingestion is platform work**, outside any student's ceiling (§32.107), and keeps its existing records.

**Governs.** §18.1, §18.5, §18.9, §19.2, §28, `eulen/accounts/credits.py`, `eulen/accounts/entitlements.py`, `eulen/inference/client.py`, `eulen/knowledge/external/firecrawl.py`, `eulen/knowledge/external/fetch.py`, `eulen/knowledge/ingestion/`.


### 32.111 What the plan restructure's review found, and the event contract's plan names

**Directed by the founder on 2026-11-12**, from a cloud review of the plan restructure (PR #116, contained in #117). Of its ten findings, five were already gone on this branch; four are fixed here, and two decisions were the founder's.

- **Purchased credits pay past the cost gate, and only they do.** The gate's refusal let a student holding enough purchased credits through, but the hold still landed by §18.7's order, so their windows paid first and the first call was then refused at the ceiling: credits bought could not be spent. An admission the gate refused now names purchased credits and draws nothing else (`Movements._land_asked`); a hold that names no ledger keeps §18.7's order. A turn waiting on Idle's running one is not a cost refusal and is never paid past. If the credits are spent by another action before the landing, the student is told the gate's refusal, not a window's.
- **The ceiling's refusal offers what still pays.** `cost_ceiling_reached` carries `overage_available` and `needed_credits`, as a window's block does, and offers credits in its words where they can be bought (§18.7). Idle's paywall is answered by a plan and offers none.
- **The instant a ceiling lifts is exact.** It was the oldest line's age-out, read from rows the total did not count and blind to costs with no line. It is now the first instant the refused action fits: the same costs the gate summed (`ledger.ceiling_costs`, built from the same filters as `cost_since`) leave the period oldest first until the rest fits, one microsecond after each turns 31 days old. Where only the student's own running work stands in the way, `reset_at` is `null`, because when that work ends cannot be known.
- **Every sale verifies the Stripe price, not only the pricing view.** A checkout, a seat's consent wording and its fallback charge now ask the same question the pricing view did (`StripeGateway.sellable_price`): Stripe must charge the configured plan price, in dollars, once per the plan's interval, at a price still active. Otherwise nothing is opened or charged (`billing_unavailable`, or the seat's pause and its notice). A fallback whose price id was replaced between attempts looks for what the old one made and charges nothing new. Purchased credits are sold only at an active, one-off dollar price, since a purchase in another currency would be paid and never granted.
- **The administrative quote and provisioning refuse with `503`** where no chat model is priced, since the seat-discount limit is computed from that price; neither answers without the limit.

**[DECIDED — founder, 2026-11-12] One free session per account, ever.** Recorded in §32.110.

**[DECIDED — founder, 2026-11-12] `user.plan_changed` names the plans Eulen has.** `previous_plan` and `new_plan` are `"idle" | "plus" | "pro" | "max"` across both tracks, with no mapping of `mach` or `escape`: neither environment is in production. The pinned contract is amended to say so (`docs/integration-eulen.provenance.md`), a test holds its row to `Tier`, and Track A's receiver and dashboard adopt the same names. The founder's brief named Plus and Pro; Max is listed because §32.109 created it and Eulen sends it.

**Governs.** §18.7, §18.8, §19.3, §19.6, §23.2, `eulen/accounts/credits.py`, `eulen/accounts/ledger.py`, `eulen/accounts/movements.py`, `eulen/billing/stripe_gateway.py`, `eulen/billing/seats.py`, `eulen/billing/admin.py`, `docs/integration-eulen.md`.

### 32.112 Skills are Eulen's own library, chosen by the student and by the model
**Decision** (founder, 2026-11-12). Every skill is written, owned and maintained by Eulen and declared in code (`eulen/services/skills.py`); no student creates, edits, publishes, adopts or deletes one, and every plan has every skill. The launch library is six citation styles in one category (APA 7, MLA 9, Chicago Notes & Bibliography, Turabian, IEEE, Harvard); other categories are deferred. Skills apply to chat answers, Deep Research reports, Council, Writer drafting, flashcards and scheduled tasks, and never to titles, conversation summaries, memory or the weekly recap. Both the student and the model choose skills: the student per message, from menus, slash commands or intent matching before sending, carried by an edit or a regenerated answer; the model on the router's classification in chat, on the plan in Deep Research and mid-run through `load_skill`, and on one `skill_selection` call elsewhere when a category is free. At most one skill per category is active from every source; the student's choice holds its category, and a mid-run load never displaces an active skill. Skills influence how Eulen writes and never what it may do (§15.2).
**Supersedes.** §15.1's three provenance tiers and the per-plan ladder (and the concept document's best-judgment matrix row for skills); §32.51's catalog and two-stage disclosure; §32.52's review surface and `SKILL_REVIEW_API_SECRET`; §15.5's dormancy of skills; the Dashboard's suggested-skill widget, which offered community skills; and the `skill_id` columns, now `skills text[]`. Two enum labels are renamed rather than re-added: `model_purpose.skill_suggestion` is `skill_selection`, and `card_set_creator.skill` is `generated`, because generation is not a skill and a set can now follow one.
**Constraint.** The model must be able to choose skills, and chat answers make no tool calls (§14.4): the router already reads every turn, so it chooses there for a few output tokens rather than a second call. A one-per-category rule decided per channel would be decided differently somewhere, so it is decided in one function. A citation style must never displace §10.12's verified marker or invent a bibliographic detail, so the style text says so in every skill.
**Data.** Eulen has not launched (founder, 2026-11-07), so migration 0060 drops `skills` and `skill_publications` and preserves nothing.
**Decided by the founder on 2026-11-13.** (1) **Holds cover the skills.** Every hold adds the longest skill instruction its request could still be given (`TURN_SKILL_TOKENS`, 543 tokens), and the selection call's prediction where the channel makes one. The skill menu the chat router carries is part of the measured turn: the record of 2026-12-15 measured router calls with it (§32.109). (2) **A numbered reference list keeps the labels it can prove** (§10.12): a line-leading `[n]` survives where a verified quotation carries `n` and the line names passage `n`'s title, and nothing else about the quotation check changes. A quotation's number is now read only on the quotation's own line, so an entry ending in a quoted title is never read as quoting it to the next entry's number. `citations.py` changed for this, which is why it is the eleventh module; it changes what a student receives and nothing a model reads. **Completed on 2026-11-15:** a label behind a list marker (`- [1] …`, `1. [1] …`, at any indentation) is a label too, since a reference list is as often written as a list; and a DOCX or PDF export rewrites each kept label to the number the export prints for that source, because an export numbers sources by first citation and the answer's labels are its passage numbers (§16.4).
**Governs.** §15, §8.2, §10.2, §12, §13, §14, §16.2, §16.3, §17.1, §26.

### 32.113 The usage-window notice's two facts, and the budget every generation response carries
**Found on 2026-11-15** by an audit for capabilities the code holds and never delivers, each proven by a test against Postgres and Redis that failed before this change (CI run 43730664973):

- **The warning repeated every hour.** It named no occurrence, and `(user_id, category, occurrence)` binds only a notice that names one, so each hourly rollup raised it again — in-app and by email — for as long as a window stayed near empty; a 5-day window refills a fifth of itself a day.
- **"Your window has refilled" was never sent**, though §17.4 decides the category carries both facts and the warning's own words promise it ("I'll tell you exactly when it refills"). The only emitter hard-coded `reset: False`.
- **No generation response carried the remaining budget** §18.8's first obligation requires. Admission read it and discarded it; only `GET /v1/usage` served the shape.

**[DECIDED — 2026-11-15] Once per descent, per pool.** A warning is sent once when a window falls to `APPROACHING_SHARE` of its capacity. "Refilled" is sent when every window the warning named is full again, found by the same hourly rollup (so at most about an hour after it fills), and only then can that pool be warned again; a student who runs low a second time before refilling is not warned twice. The notices are the state: each names its place in its pool's sequence as its occurrence (`eulen/analytics/jobs.py`, `_disclose_windows`).

**[DECIDED — 2026-11-15] A `budget` event ends every generation's stream.** It is emitted after the turn has settled and immediately before its terminal event — `done`, `stopped` or `error`, a dispatch failure and a reattachment after the buffer expired included — and carries exactly `GET /v1/usage`'s body (`usage_snapshot` in `eulen/accounts/capabilities.py`). In a shared thread only the turn's author receives it. A budget that cannot be read is left out rather than holding back the end.

**Governs.** §17.4, §18.8, `eulen/analytics/jobs.py`, `eulen/chat/turn.py`, `eulen/chat/conductor.py`, `eulen/chat/streaming.py`, `eulen/accounts/capabilities.py`.

### 32.114 The Track A feed's last three deviations, in the contract's shapes
**Decision** (founder, 2026-11-16). Eulen sends `usage.window_summary`, `system.health_snapshot` and the disposable-domain `abuse.flag_raised` exactly as the pinned contract (`docs/integration-eulen.md` §4) publishes them, ending the three deviations its provenance record had held "pending Track A's word" since 2026-10-16 (§23.2).

- **`usage.window_summary` is one event per student, window and settled period.** Track A's receiver sums `credits_used` and `overage_credits_used` across every summary of a window, and per day (`aimware/reporting/eulen_aggregation.py`), so each summary covers its own period: the window's length, aligned on the epoch, summarised once every hold that could charge in it has closed (the hold lease and fifteen minutes). `credits_used` is the student's own ledger lines on settled actions in the general pool's windows within the period; `overage_credits_used` the same for purchased credits, from either pool; `credits_limit` the window's capacity on the student's plan. A student charged nothing in a period gets no summary: at Track A's default throttle (300 a minute) one per student per period would outrun a large roster, and it would change no figure Track A reports but the count. The event is no longer one batched object an hour.
- **`system.health_snapshot` is one event per component, every fifteen minutes.** The dependencies `/health/ready` probes, by their readiness names, probed by the worker over its own clients: a required store that fails is `down`, the advisory model provider `degraded`; and the four §25.3 signals with a threshold (`citation_verification`, `hold_overruns`, `absorbed_cost`, `retrieval`), `degraded` exactly where `breaches` alerts. A component nothing measured or configured sends nothing, rather than `ok`. The other three signals have no threshold, so nothing decides when they are degraded, and they stay in the log alone.
- **A disposable-domain signup is `email_verification_failed`**, the contract's value for a failed check on the address, with `detail: "disposable_domain"` so the cause is kept. It was `disposable_email`, outside the four values.

**Retry safety.** Each summary's id names its student, window and period, and each health event's its window and component, so neither is produced twice. The usage rollup's batched event had also been what kept a retried pass from streaming its Tinybird rows twice; that guard is now a marker per dispatched pass, kept in the cache keyspace under the due row's id (`_first_run`), and the stream is appended last.

**Governs.** §23.2, §25.3, `eulen/analytics/jobs.py`, `eulen/analytics/metrics.py`, `eulen/security/abuse.py`, `eulen/accounts/service.py`, `eulen/worker.py`, `docs/integration-eulen.provenance.md`.

### 32.115 Account emails: the identity provider hands them to the backend, which writes them in the student's language and Eulen's design
**Decision** (founder, 2026-11-23, recorded in the frontend's decision log as D20). Sign-up confirmation, password reset and every other account message the identity provider can send are rendered by the backend and sent through Resend (§32.15), in the student's language, to the frontend's approved design (`eulen-frontend` `docs/design/components/AuthEmail.md`). The identity provider's own templates and mailer are no longer used.

**How.** GoTrue v2.197.0 calls an HTTP hook instead of its mailer when one is enabled (`internal/api/mail.go:816-880`). The backend serves it at `POST /webhooks/account-email` (`eulen/accounts/send_email_hook.py`), a machine route in `PUBLIC_PATHS` authenticated by signature:

- **Verified before anything is read.** Standard Webhooks, as GoTrue signs it — `v1,<base64 HMAC-SHA256 of "{id}.{timestamp}.{body}">` with the secret's base64 body as key (`internal/hooks/hookshttp/hookshttp.go:136-155, 259-287`) — every signature against every configured secret in constant time (two secrets during a rotation), the timestamp within five minutes, the request id recorded in Redis for ten so a copy is refused, and the body capped at 64 KiB. No secret configured is a bare `503`; a bad signature a bare `401`.
- **Strict.** The payload must be exactly the pinned version's (`v0hooks.SendEmailInput`, `mailer.EmailData`): a field another version adds is refused until CI's end-to-end run has been through it.
- **Every reachable message, and only those.** Under Eulen's configuration GoTrue can ask for `signup`, `recovery`, `magiclink` (through `POST /otp`: magic-link sign-in stays enabled and supported, and this message is intended product behaviour, by founder decision D21 of 2026-11-28), `email_change` (one message to each address, each with its own hash; GoTrue's fields are crossed and are read the way its own templates read them, `templatemailer.go:264-279`) and `reauthentication` (a code). It never asks for `invite` (admin credential only) or the seven `*_notification` types (each needs a setting Eulen does not set); asked anyway, the backend refuses and the request fails visibly.
- **Language.** The Eulen account's saved preference if the account exists; else `user_metadata.locale` if it is exactly `ar` or `en` (the client sends it at sign-up; for an OAuth sign-in GoTrue fills it from the provider's claim); else `DEFAULT_LANGUAGE`. The saved preference is never empty, so the sign-up language is carried into it: GoTrue puts `user_metadata` in every access token (`internal/tokens/service.go:84, 724`), and when the first authenticated request creates the Eulen account, `create_account` saves an exactly-`ar`-or-`en` `locale` from it as `users.preferred_language` (otherwise the default stands; `Accept-Language` is not used). An Arabic sign-up therefore stays Arabic after its account exists, in these emails and every other string the backend emits, until the student changes it (D20; `AuthEmail.md` §2, §6; confirmed as founder decision D23, 2026-11-28: the saved sign-up language governs every email the backend sends until the student changes their preference).
- **Links** are `<CLIENT_ORIGIN>/verify?token_hash=…&type=…`, built from configuration and never from the request's `redirect_to`. The client posts both values to GoTrue's `POST /verify`, which finds the token by its hash, `pkce_` prefix included (`verify.go:644-658`).
- **Rendered** as designed HTML and a plain-text part with the same words (`eulen/accounts/account_email.py`, in the layout every email shares, `eulen/accounts/email_layout.py`): `lang`/`dir` on the document and every layout table, alignment per language, the product name and addresses isolated, links and codes left to right, no remote content — the app icon travels as an inline attachment — and the mail provider's click tracking off for the sending domain (`OPERATIONS.md`).
- **Failure fails the request.** GoTrue calls the hook inside the transaction that stores the token and rolls back on an error (`mail.go:335-347`), so the backend answers every failure in the hook's error contract (`hookserrors.go`): `429` for the provider's per-second limit, `503` for anything that may clear, `500` for a type it does not send — within four seconds of GoTrue's five (`hookshttp.go:27`). The student sees a failed request and asks again; nothing half-issued is left.
- **Confidentiality.** The token, its hash, the link and the code reach no log line, no Sentry event and no row; the only thing stored is the request id. Resend's own message log keeps a sent message's content for its retention period, as it did when the identity provider sent through Resend's SMTP.

**Go-live (founder decision D24, 2026-11-28).** The committed sequence: (1) deploy the backend with its four settings — `ACCOUNT_EMAIL_HOOK_SECRETS`, `CLIENT_ORIGIN`, `EMAIL_API_KEY`, `EMAIL_FROM_ADDRESS` — and verify it is ready; (2) update the identity service's configuration with the hook variables; (3) remove the obsolete email settings, every `GOTRUE_SMTP_*` except `GOTRUE_SMTP_MAX_FREQUENCY`. Real email delivery is enabled only after three **mandatory acceptance tests** pass: (a) rendering verified in Gmail, Outlook and Apple Mail; (b) real delivery through Resend verified; (c) link tracking disabled, with proof that links are not rewritten and one-time tokens are not exposed. They have not been run; the steps are in `OPERATIONS.md`.

**What still applies on the identity provider.** `GOTRUE_SMTP_MAX_FREQUENCY` (1 s per address, checked before every message whatever sends it, `mail.go:323-327`) and `GOTRUE_RATE_LIMIT_EMAIL_SENT` (`mail.go:793-814`). Its SMTP settings and `GOTRUE_MAILER_URLPATHS_*` are removed, and its entrypoint refuses to start with the hook off or an SMTP transport configured.

**D5 (a).** The account emails have no second channel, so a production `api` refuses to start without a hook secret, a client origin and a configured mailer (`account_email`, `EULEN_MODULAR_MONOLITH.md` §3.3).

**Ruled out.** (a) *GoTrue's own templates, customised* — they can branch on the sign-up metadata but cannot see the Eulen account's saved preference, they would be a second copy of the words and design outside the backend that owns every other student-facing string (§22.1), and the founder's decision routes these emails through the backend's mail service. (b) *Sending through the durable notification rows* (§17.4) — a one-time link stored in a row is a credential at rest, and an account email is not a notification a student can switch off. (c) *A dependency for Standard Webhooks* — the verification is a dozen lines over the standard library, held to the reference library's own test vector.

**Evidence.** CI's `Account email (end to end)` job runs the pinned image against the real backend on every pull request and follows sign-up, reset, sign-in link and email change from GoTrue's hook call to the link honoured by `POST /verify` (`tools/account_email_e2e.py`).

**Governs.** §6.2, §17.4, §22.1, `eulen/accounts/account_email.py`, `eulen/accounts/email_layout.py`, `eulen/accounts/send_email_hook.py`, `eulen/services/mail.py`, `vendors/supabase_auth/`.

### 32.116 Notification emails in Eulen's one email design
**Decision** (founder, 2026-11-28, D22; implemented 2026-12-03 by founder instruction: "unify the design of usage, billing, and notification emails according to the `AuthEmail` design and Eulen's visual and design identity, providing both HTML and plain-text versions"). Every notification email (§17.4) is rendered by the layout the account emails use (`eulen/accounts/email_layout.py`, the frontend's `docs/design/components/AuthEmail.md` §3), so there is one email design and one set of tests, not a second copy.

**What every notification email is.** The app icon as an inline attachment; a heading; the body; one button, **Open Eulen**, leading to `<CLIENT_ORIGIN>/` with the link written out beneath it; a hairline rule; and a footer saying which of the student's email switches sent it and that it can be turned off in the notification settings. Both parts carry the same words. The language is the student's saved preference (D23); `lang`/`dir` sit on the document and every layout table; numbers, dates and prices are written for the reader's locale, in Arabic-Indic digits in Arabic (`FRONTEND_TECH_STACK.md` §5.4); the streak's count agrees with its noun per CLDR plural category; a task's or an institution's name is escaped and isolated (`<bdi dir="auto">`, first-strong isolates in text). Nothing remote is loaded and nothing is tracked.

**The inventory.** One deliverer sends every notification email (`Notifier.deliver`), one per category and variant:

| Category | Sender | Variants |
|---|---|---|
| Streak milestone | `retention/jobs.py`, a rung of `MILESTONES` reached | one, per rung's plural form |
| Agent task | `agent/tasks.py`, `agent/deep_research.py` | a new result; a run that could not finish; a pause, alone or after either |
| Council ready | `agent/council.py` | one |
| Weekly recap | `retention/jobs.py`, a recap stored | one, naming the week |
| Usage window | `analytics/jobs.py`, once per descent per pool (§32.113) | running low, refilled — each for messages or for web searches |
| Billing | `billing/seats.py`, seven days before a seat ends | the saved card will carry the plan (the price named), or the plan will pause |

**Corrections made with it.** The task email said a degraded task "couldn't reach what it watches" for every degraded run, which is untrue of a research run that failed or of Eulen's own error; it now says the run could not finish, which is true of all three, and a pause is said when the payload records one. The usage warning promised to say "exactly" when a window refills, which the hourly sweep cannot keep (§32.113); it now promises the notice and no moment. The generic billing sentence ("There's an update on your billing.") had no sender and was removed. CLDR's Arabic price ends in the Latin `US$`, whose `$` is drawn as `$US` before an Arabic word; `price_text` now follows every Arabic price with a left-to-right mark, and groups English thousands (`$1,234.50`), everywhere a price is written, the seat-fallback consent included (consent version `2026-12-03`).

**Delivery.** The message is keyed to its row (`Idempotency-Key: eulen-notification/<id>`), so a send re-asked through a rate limit or a delivery repeated before `emailed_at` was written is one email. A deployment with no `CLIENT_ORIGIN` sends the same words without a button. A payload the email cannot be written from — a sender defect — costs the email and not the sender's job: the row is already committed and streamed, so the deliverer logs an error naming the category (no payload value) and leaves `emailed_at` empty; every sender's own tests write its real payload, so such a drift fails there first.

**Governs.** §17.4, §22.1, `eulen/accounts/email_layout.py`, `eulen/services/copy.py`, `eulen/services/notifications.py`, `eulen/services/mail.py`.

### 32.117 One-click unsubscribe from every notification email
**Decision** (lead decision under the founder's delegation, 2026-12-03). Every notification email (§17.4, §32.116) carries RFC 2369's `List-Unsubscribe` with an `https` URL and RFC 8058's `List-Unsubscribe-Post: List-Unsubscribe=One-Click`, per category, and its footer adds a direct **Turn off these emails** link beside the pointer to the notification settings. Account emails (§32.115) carry neither: they are requested, required messages, not a subscription.

**The link.** `<API_ORIGIN>/v1/notifications/unsubscribe?token=…`. The token is `<account id hex>.<category>.<issued day>.<signature>`, HMAC-SHA256 under `NOTIFICATION_UNSUBSCRIBE_SECRETS` with a purpose prefix, base64url. It names no address and grants one thing: turning one category's **email** off for one account (`notification_preferences`, channel `email`; the in-app switch is untouched). It is good for a year and a day from the day it was issued (`UNSUBSCRIBE_TOKEN_LIFETIME`): long enough that an old email still works, bounded so every email ever sent is not a standing switch. Keys rotate as two `|`-separated entries, the first signing and either verifying.

**The endpoint** (`eulen/retention/router.py`, public in `PUBLIC_PATHS` because the token is its credential):
- **`POST`** with RFC 8058's body (`application/x-www-form-urlencoded` or `multipart/form-data`) turns the category off and answers the page saying so. Idempotent: a replay or a second press gives the same answer and the same state. A `POST` without that body changes nothing and answers the page that asks.
- **`GET` changes nothing.** Mail scanners and link previews open every link in a message, so the footer link opens a page that names what would stop and what would not, with one button that posts the body above to the same address.
- **CSRF.** There is no session or cookie to ride: a forged request needs the token, and whoever holds it can already do exactly this. **Replay** changes nothing. **Rate limit:** 30 links that do not verify, a minute, per attributable client address. Valid links are not counted: a mail provider sends every user's one-click request from a few shared addresses, and a limit on all requests would refuse the client RFC 8058 is for, while probing is all failures. An unattributable address is not limited, as §19.6's redeem limit is not, and is logged. **Logs:** the access log's `token=` is redacted (`observability/redaction.py`); a rotating key's entries are each scrubbed. A token longer than any issued, non-ASCII or missing gets the "doesn't work" page, never an error; a token issued up to a day ahead of the verifier's clock is accepted. **Body cap:** 4 KiB at the transport (`security/body_limit.py`). An altered, foreign-key, future or expired token answers `400` with a page that points at the settings; a deleted or unknown account is told its emails are off and nothing is written.
- **The page** is rendered in the email design (`email_layout.render_page`), in the student's saved language — or the browser's, where the account is gone — under a content policy of its own (`PAGE_CONTENT_SECURITY_POLICY`: its stylesheet by hash, its icon as `data:`, `form-action 'self'`), which `security/headers.py` keeps in place of the API's `default-src 'none'` for this path only. `Cache-Control: no-store`; no script.

**Configuration.** `NOTIFICATION_UNSUBSCRIBE_SECRETS` (standard base64, at least 32 bytes) and `API_ORIGIN` (`https`). A production process with `EMAIL_API_KEY` refuses to start without both (`config/production.py`); a development deployment without them sends notification email without the headers and the link. **Category names** a student meets — footer, page, the settings screen — are `services.copy.CATEGORY_NAMES`, one per `notification_preferences` category.

**Governs.** §17.4, `eulen/services/notifications.py`, `eulen/services/copy.py`, `eulen/accounts/email_layout.py`, `eulen/retention/router.py`, `eulen/security/headers.py`, `eulen/security/body_limit.py`, `config/production.py`.

### 32.118 `near`: the budget says when the composer's signal is due
**Decision** (lead decision under the founder's delegation, 2026-12-06, at the frontend's request: `eulen-frontend` `docs/design/20-chat.md` §13, decision U1). Every budget §18.8 discloses — `GET /v1/usage`'s `general` and `web_search`, and so the `budget` event that ends every generation's stream (§32.113), which carries the same body — carries `near: bool` beside `fraction_remaining`. Until now a client could show `EULEN_UX_BLUEPRINT.md` §10.3's lighter signal only by comparing `fraction_remaining` with a threshold of its own, which is a rule compiled into the client: the failure §26.2's capabilities endpoint exists to prevent.

**The rule.** `near` is true when `0 < fraction_remaining <= usage_near_fraction_remaining` (`Budget.near`, `eulen/accounts/credits.py`), so it judges the tighter window, as `fraction_remaining` does. The setting defaults to `0.25` — "more than roughly three-quarters spent" — and boots only strictly between 0 and 1. **An empty pool is not near.** Exhaustion is its own state, with its own response (`window_exhausted`, naming the window that bound and its reset instant), and a pool that reported both would give a client two signals for one fact; a window without capacity reads as empty, as it already does. **It is deliberately earlier than §17.4's notice** (`APPROACHING_SHARE`, a fifth, §32.113): the quiet signal in place comes first, the notice that interrupts after it.

**Not the Dashboard's usage widget.** `GET /v1/dashboard`'s `usage` is its own shape (decimal strings, no `fraction_remaining`) and is unchanged: the composer reads `GET /v1/usage` and the stream.

**Governs.** §18.8, `config/base.py`, `eulen/accounts/credits.py`, `eulen/accounts/capabilities.py`.

### 32.119 `orjson`'s four advisories are accepted in the development audit until a fixed release exists
**Decision.** `ci.yml`'s audit of every dependency group ignores exactly PYSEC-2026-4403, 4404, 4405 and 4406, each with its reason beside it; the deployed-set audit still carries no exception (§32.95). Review by **2027-01-10**. Remove all four as soon as `orjson` publishes a fixed release (move the lock to it and drop the ignores), or at once if `orjson` ever reaches the deployed set. **[DECIDED — founders, 2026-12-11]**
**Evidence.** On `uv.lock` at `main` 0c966240, `orjson` 3.12.0 is reached only from the `dev` group, through `ragas` and `langchain-community`, by way of `langsmith` and `langgraph-sdk` (`uv tree --frozen --invert --package orjson --all-groups`); the deployed export (`--no-dev --group ingest`) and the base install hold no `orjson`, and nothing under `eulen/` or `config/` imports it. OSV publishes all four against every release through 3.13.0, the latest on PyPI (`last_affected: 3.13.0`, or a version list ending there), with no `fixed` event, and GitHub's advisories (GHSA-8w9h-qcf8-jg86, GHSA-gxwc-9pfr-x84p, GHSA-xx49-6mph-j9xm, GHSA-x24x-6cph-g679) name no patched version. `langgraph-sdk` imports it with no fallback; `langsmith` imports it behind a fallback to `json` and uses it as its serializer when present. Whether the evaluation harness would run with `orjson` excluded from resolution, as `diskcache` was on 2026-11-16, was not tested.
**Implementation.** `tests/eulen/test_ci_audit.py` pins the four ignores, their reasons, the review date and the removal condition, and walks the lock to assert `orjson` is reachable from `dev` and not from the base set plus `ingest`.
**Ruled out.** (a) Excluding `orjson` from resolution, for now: `langgraph-sdk` hard-imports it, so exclusion would need the evaluation harness proven without it, and the founders chose the dated exception. (b) Moving to a newer `orjson`: none is fixed. (c) Ignoring the four in the deployed-set run too, or ignoring by package: either would let a later advisory through unread.
**Governs.** §32.95, `.github/workflows/ci.yml` (`audit`), `tests/eulen/test_ci_audit.py`.

### 32.120 What enters a turn's context: earlier words and cited evidence come back when a message needs them
**Decision** (2026-12-11, at the founder's request for a context layer rather than a larger window). The default is to show less. A turn carries its instructions, the student, a summary and the last messages; everything else stays in the database and has to earn its place in a turn.

**What was wrong.** Four things, found by reading the path a turn takes:
1. A long thread was held as a summary and six messages, and the figures and wording the summary left out could not be reached again.
2. A cited passage was shown on the turn that found it and never after.
3. Compaction counted messages and not their length, so a thread of few, long messages passed the whole budget and lost its oldest messages with no summary in their place.
4. `retrieval.descend` kept one passage of each document, in every rung (§10.1.1).

And Deep Research wrote its report from passages alone, without its plan or its own notes on what stayed thin (§12.3).

**What was built.** §8.6's recall and length trigger, §10.12's cited evidence, §12.3's research notes (carried since by the record of §32.121), the fix of 4, and a compaction instruction with headings: what is being worked on, asked of Eulen, decided and why, established and from what source, set aside and why, and still open.

**Measured** (`eval/context/README.md`): over an 82-message conversation in each language, the exact words a question needs were in front of the model for 46 of 48 questions, against 2 with the tail alone, for 366 to 691 tokens more per question where sending the whole conversation costs 14,684 (English) and 26,239 (Arabic). It takes 33 ms in English and 48 ms in Arabic, with no model call.

**Words and not vectors.** A follow-up names what it is about in the conversation's own words, the comparison is free, and it gives the same answer every time. A question that shares no word with what it refers to finds nothing, and its turn is what it was before. The classifier's search terms carry an Arabic question to an English answer.

**Left alone, and why.** Memory already promotes selectively, from the student's own turns only (§11). Deferred tool definitions and code-driven tool calls pay for themselves with tens of tools; chat offers none and Deep Research two. Deep Research and Council read a thread's last 20 messages and not its summary (`agent_context_max_messages`); a run started deep in a long thread therefore sees only its recent part.

**Cost.** A chat turn's hold adds the most both can bring back (`TURN_CONTEXT_TOKENS`, 3,500 tokens), one credit at every level; what is not used is returned at settlement. The hold record of 2026-12-15 measured turns with `eulen/chat/compaction.py` and `eulen/chat/recall.py` as they are (§32.109); the corpus's three-turn threads never compact, so what the new compaction instruction does to a summary's cost, or to answers, has not been measured.

**Governs.** §8.4, §8.6, §10.1.1, §10.12, §12.3, §18.5, `eulen/chat/recall.py`, `eulen/chat/compaction.py`, `eulen/chat/turn.py`, `eulen/knowledge/lexical.py`, `eulen/knowledge/retrieval.py`, `eulen/inference/context.py`, `eulen/agent/deep_research.py`, `eulen/accounts/pricing/holds.py`.

### 32.121 Deep Research is planned tasks, checked findings and a re-plan, not one long conversation
**Decision** (2026-12-11, implementing the request for research orchestration; for the founder's review with its pull request). A run's rounds were one growing conversation: the model chose its next search with everything before it in view, its angles were a hint in a sentence, its notes were never checked, and nothing recorded which part of the question was still unsupported. §12.3 now describes what replaces it. One mode, one pool, the same hold, ceilings, search allowances and exactly-once ending (§12.2, §12.5).

**What each rule is for.** They follow Anthropic's published engineering notes on multi-agent research, context engineering, long-running agents and evaluation.
- *Tasks with a stated question, sources, boundary and deliverable* — vague delegation is what makes parallel workers duplicate each other and leave gaps.
- *Effort follows the question* — one task for a narrow question, three at most. Separate workers cost more tokens, so they are bounded by the same allowances one conversation had.
- *A clean context per task* — what a round re-reads no longer grows with every earlier round; what crosses between rounds is the record (about 2,000 tokens at most), not a retelling.
- *Code checks the findings* — the worker that made a claim does not judge it. Quotation is checked rather than asked for; entailment is not checked (below).
- *The record keeps dead ends and gaps* — the next plan takes a different route, and the report admits what it could not establish.

**The first round is the wide one.** When more than one task is planned a round may spend up to half of what is left of the run's allowance (eight searches go 4, 2, 1, 1); a single task is paced as a round always was. The run's totals are unchanged.

**Corrections made with it**, in `inference/metered.py`:
- A resumed run's holds reused the names of the holds its previous attempt had landed, and a hold already landed extends nothing, so its steps ran unheld. Each attempt's holds are now its own.
- Calls in flight together are each counted as spoken for, and a call that reports closes its own exposure against the 31-day ceiling (§32.108) rather than the oldest of its purpose. Council's side-by-side takes gain the same.

**Cost, modelled and not measured.** With the real prompts, pacing and token counts, and 450-token passages: the research before a report sends about 40% fewer input tokens in all (120,000 → 66,000–74,000), but about twice as many that are not cached (12,600 → 22,000–25,000) and 33–55% more output, because checked notes and plans are longer. At DeepSeek's peak prices that is about $0.011 → $0.016–0.018. Steps taken one after another are 11 for a wide run against 12, and up to 17 for a question that stays one task for all six rounds, which plans between each.

**What is not established.** (a) Report quality on live providers is unmeasured: comparing the two designs costs provider spend. (b) A finding's quotation is proved to be in its source; that the claim *follows* from it is not. A figure the source does not contain is marked for the report to check; anything subtler than a figure rests on the report being written from the passages. The report's own citation check (§10.12) proves quotations too, not reasoning. (c) The stop thresholds (§32.47) were chosen on one-conversation runs. (d) Turn holds were re-measured on 2026-12-15 with this code (§32.109); a research step is held as it comes, and one that writes more than its hold is debited the difference (§18.6).

**Ruled out.** (a) *A second, "multi-agent" mode* — §12.2 decides there is one. (b) *Asking a model whether to stop* — §12.3 decides that nothing does. (c) *A critic model over the notes* — a call per task for what a string comparison settles better. (d) *Cancelling a round's other tasks when one fails* — the provider bills a call cancelled in flight, for nothing kept.

**Governs.** §12.3, §12.5, `eulen/agent/deep_research.py`, `eulen/agent/findings.py`, `eulen/agent/research_tools.py`, `eulen/agent/checkpoint.py`, `eulen/inference/metered.py`.

### 32.122 Memory accumulates: several facts a message, earlier conversations at the start of a new one, and a review of the whole store
**Decision** (2026-12-12, founder: strengthen the existing memory rather than add a second system; build three of the four proposed changes; defer every paid measurement). The memory of §11 and the recall of §8.6 are kept, with their boundaries: only the student's own turns are extraction candidates (§11.8), a system change is a supersede, the store is bounded (§11.5) and the event outbox never carries a fact's text.

**What was wrong.**
1. The judge answered with one operation, so a message that stated a decision and corrected a fact kept one and lost the other.
2. Nothing it was told to remember covered the student's own work: what they decided, what did not work for them, what they are partway through.
3. A new conversation started from zero. Recall (§32.120) reached only the conversation it was in, and memory held facts, not the work itself.
4. Nothing ever read the store whole. The judge compares a message against the ten facts closest to it, so two facts saying one thing, a fact a later one contradicts, and a fact about last month's exam stayed until the ceiling evicted the oldest.

**What was built.**
- 1 and 2: `lifecycle.MemoryJudgements`, at most four operations, refused whole if two name one fact; the instruction names decisions, failed approaches and unfinished work.
- 3: `recall.across` over `chat.service.earlier_conversations` (§8.6), without a model call.
- 4: `memory.consolidation` and `user_memories.reviewed_at` (migration 0082), §11.3. Every retirement is checked against the rows under the student's lock, as the judge's is: nothing is retired where either fact changed while the reviewer read them, where the fact is the student's own or one it was not shown, or where the fact kept for a duplicate reaches fewer answers.

**Ruled out for now.** The fourth proposal, showing a fact's provenance in the panel and searching it, was not chosen.

**What is not established.** None of it is measured. B6's sealed read covers the one-operation prompt (P1e), not this one (P2, `eval/memory/PREREGISTRATION.md` D13). How often reviews fire and what they retire, and whether earlier conversations help an answer, are unknown. The hold record of 2026-12-15 measured turns with all three (§32.109); a turn whose judge writes more facts, or whose job runs a review, than the measured ones did can cost more than its retention, and the difference is debited (§18.6). The uncalibrated bound counts the review (`POST_TURN_CALLS`, 6). A review reads about 340 tokens plus about 50 a fact, at most about 10,400 at the ceiling. Earlier conversations fit inside `TURN_CONTEXT_TOKENS`, unchanged.

**Governs.** §8.6, §11.3, `eulen/memory/lifecycle.py`, `eulen/memory/consolidation.py`, `eulen/memory/service.py`, `eulen/chat/jobs.py`, `eulen/chat/recall.py`, `eulen/chat/service.py`, `eulen/chat/turn.py`, `eulen/accounts/pricing/holds.py`.

### 32.123 Long work is kept as a record the code holds to the student's words, and continues past a full window
**Decision** (2026-12-13, founder: no new surface — build long-horizon work into how the agent plans, executes, tracks and verifies across chat, Deep Research, Council and tasks; auto-resume is the student's switch, on by default; no paid measurement, the hold re-measurement deferred).

**What was wrong.** A long piece of work lived only in its messages. Past the recent window and the compaction summary (§8.6), the goal and the requirements were whatever a prose summary last said they were; nothing recorded which requirements had been met, and nothing could tell the model the work was not finished. A Deep Research run or Council session started from the thread saw only its last messages. A message or task occurrence that met a full window stopped there.

**What was built.**
- The work record (§8.6.1): `eulen/chat/work.py`, `work_records`, `Purpose.WORK_RECORD`, `maintain_work_record` (`chat/jobs.py`), placed by `inference/context.py` and read by `agent/context.py` and `agent/tasks.py`. Its rules follow long-running agent practice: the model may change a requirement's status but never the requirement, completion is judged by a separate strict evaluator against the original words, and decisions and rejected approaches are kept so a fresh context does not repeat them.
- Auto-resume (§7.9, §14.2): `users.auto_resume`, `turn_requests.resume_at`, exposed on `GET /v1/me` and `PATCH /v1/me/preferences`.

**Not changed.** Deep Research's stop at a full window still delivers what it has researched (§12.5); auto-resume covers chat turns and task occurrences. Memory (§11) is unchanged and does not feed the record.

**What is not established.** Not measured: how often the evaluator proposes a change the code refuses, and whether a record makes answers to long work better. The hold record of 2026-12-15 measured the call (§32.109): a refresh runs at the turn's own reasoning level [DECIDED — founder, 2026-12-15], and at Max writes a median of 15,350 output tokens, which is most of Max's 41-credit retention. A measured turn's hold adds the block's bound (`TURN_WORK_RECORD_TOKENS`, 2,500), and a refresh that costs more than the turn's retention is debited the difference (§18.6).

**Governs.** §7.9, §8.4, §8.6.1, §9.4, §14.2, `eulen/chat/work.py`, `eulen/chat/jobs.py`, `eulen/chat/conductor.py`, `eulen/chat/turn.py`, `eulen/inference/context.py`, `eulen/agent/context.py`, `eulen/agent/tasks.py`, `eulen/accounts/pricing/holds.py`, `eulen/analytics/account_export.py`.

### 32.124 Answers can be rated, and a finished answer suggests what to ask next
**Decision** (2026-12-14, founder: a student marks an answer Helpful or Not helpful, with optional reasons and a note, per answer and per account, changeable and removable, used only internally and never shown to other members; up to three follow-up questions are written after each finished answer and stored on it, at Eulen's cost, never counting against the student's allowance or credits).

**What was built.**
- Answer feedback (§7.10): `answer_feedback` (migration 0086), `eulen/chat/feedback.py`, `PUT/DELETE /v1/messages/{id}/feedback`, `MessageResponse.feedback`, the error codes `not_an_answer` and `answer_not_finished`. Exported with the account (§25.4) and copied onto a departure snapshot with the answers it rates.
- Follow-up questions (§7.11): `messages.follow_ups` (migration 0086), `eulen/chat/follow_ups.py`, the job `generate_follow_ups`, the activity event `follow_ups`, `MessageResponse.follow_ups`, the switch `FOLLOW_UPS_ENABLED`, and `Purpose.FOLLOW_UPS`, admitted to §9.4's enum under its rule.

**Why Group A and not Group B.** "Never against the student's allowance" could have been met by attributing the call to the turn as an absorbed line (§18.9 Group B). That was not chosen: Group B is bounded by the student's absorbed budget and cleared against their 31-day cost ceiling, so a student near either would lose their questions, or have Eulen's spending count against a limit that is theirs. The call is made through `MeteredInference.platform` instead, which gained `PlatformWork.parse` for it — streamed with no student, no reservation and no ceiling.

**What is not established.** None of it is measured: what follow-ups cost in practice, how often an answer gets none, whether students press them, and what ratings say about answers. The hold record is unaffected by the call, which no student is held for.

**Governs.** §7.10, §7.11, §9.4, §18.9, §25.4, §26.2, `eulen/chat/feedback.py`, `eulen/chat/follow_ups.py`, `eulen/chat/jobs.py`, `eulen/chat/conductor.py`, `eulen/chat/router.py`, `eulen/chat/service.py`, `eulen/chat/streaming.py`, `eulen/inference/metered.py`, `eulen/analytics/account_export.py`.


### 32.125 Council is a mode of Chat
**Decision** (founder, 2026-12-15). Council stops being a top-level surface and becomes a Chat mode, exactly as Deep Research is: a student turns it on in a thread's composer and asks; the deliberation runs in the background, shown live in that thread as an activity trail; and Eulen's synthesized answer is written into the thread as an assistant message. This overrides the earlier decision that Council is "an independent, top-level surface... not a mode inside Chat" (§13.1, `EULEN_UX_BLUEPRINT.md` §4.7, §7.6).

**What was built.** `POST /v1/threads/{id}/council` with Deep Research's thread rule; `council_sessions.thread_id`, `message_id` and `trail_seq`, and `council_trail_items` (migration 0088, which also gave every past session a thread, its answer and its trail); delivery in the completing transaction, then `delta`s and `done` with the message's id; `council_trail` on the session's stream and `GET /v1/council/sessions/{id}/trail`; `council_progress` on the thread's activity stream and `ThreadDetail.council_sessions`; `MessageResponse.council_session_id` and `council_question` for the session's student, and `report: council`; `council_ready` carrying the answer's `message_id`; the recovery sweep delivering, once, an answer the previous release completed after the migration ran (`council.deliver_undelivered`); and a report's export titled with its question for its student alone, for Deep Research too. The shared trail machinery — ordered publishing, retries, the read's last position, the delivered answer's stream — is `trail.py`'s, used by both trails; Deep Research's wire contract is unchanged. Retired with the surface: `POST` and `GET /v1/council/sessions`, the `council_stage` event, and the request body's `thread_id`.

**Choices made in building it, for the founder's review.** (a) A trail step is written in the transaction that keeps the call it reports, so a resumed session never redoes one and there is no reset event; a client following the research trail's rule needs none. (b) A step's sentence is withheld rather than shown wherever a cheap guard cannot tell it is the student's (§13.2): it may withhold a sentence that was fine, never show one that was not. (c) Everyone in a shared thread sees a session start and end and its answer, as with a Deep Research run; its question, trail and perspectives are its student's alone. (d) The `council_session` export kind is kept for exports already requested and stored; a Council answer is now exported as a message. (e) The past-session migration gives a thread only to completed sessions (founder, 2026-12-15), and keeps the threads and messages it wrote on rollback, because they are the students' conversations now; a rollback followed by sessions on this release and a re-upgrade gives those sessions a second thread with their answer, which is accepted. (f) A Deep Research or Council report exported by a reader who is not its student is titled with the thread's title, or a neutral title in the exporter's language (`accounts.copy.EXPORT_NEUTRAL_TITLE`, "Eulen export" / «تصدير من Eulen»), never with the question the thread's read withholds from them (founder, 2026-12-15).

**What is not established.** Nothing about the sentences is measured on live providers: how often a take writes a usable closing line, and how often the guard withholds a good one. The hold record predates the closing-line instructions; the 440 input tokens and eight sentences of output a session adds are inside each call's own clearance (§32.108) and are re-measured with the next calibration.

**Governs.** §7.5, §12.2, §13, §16.4, §16.5.1, §26.2, `eulen/agent/council.py`, `eulen/agent/council_trail.py`, `eulen/agent/trail.py`, `eulen/agent/router.py`, `eulen/agent/queries.py`, `eulen/agent/study_groups.py`, `eulen/chat/agent_reads.py`, `eulen/chat/router.py`, `eulen/chat/schemas.py`, `eulen/chat/streaming.py`, `eulen/retention/router.py`, `eulen/workspace/exports.py`, migration 0088.

### 32.126 Plans are public; the web app moves to `app.eulen.ai`
**Decision** (founder, 2026-12-18). Eulen gets a marketing site at `eulen.ai` (`staging.eulen.ai` in staging), and the web app moves to `app.eulen.ai` (`app-staging.eulen.ai`). The site's pricing page is pre-rendered and reads prices in the browser at load time, from the backend, which computes them from Stripe (§19.3) — never from a copy in the page.

**What was built.** `GET /v1/plans`, public (`PUBLIC_PATHS`), answering `PlansResponse`: the plan-level half of `CapabilitiesResponse`, which now extends it, assembled by one function (`_published`, `eulen/accounts/capabilities.py`) that both routes call, so the public page and the signed-in plan surface cannot describe a plan differently. It reads no `Authorization` header and no account. Three things keep an anonymous route from becoming a lever on the processor or the process: the catalogue (`billing/catalogue.py`) reuses one answer per process for `PLANS_REUSE` (60 seconds), failures and empty answers included, behind one lock, so Stripe is asked at most once per process a minute however many requests arrive — the price cache alone left a failed read uncached, so an outage would have been retried by every visitor; each attributable address is counted against `plans_rate_limit_per_address_per_minute` (120, §6.4), keyed as §19.6's redemption limit is; and a broker that cannot run answers `billing_unavailable` (`503`) rather than serving unlimited. The response carries `Cache-Control: public, max-age=60` — exactly the server's own reuse, so a cached copy is never older than what the server would answer. Nothing for sale is an empty `plans`, as in `GET /v1/capabilities`.

**Origins.** Production's CORS list is the app and the site; staging's is both of its own and both of production's (the shape staging's list already had); staging's preview pattern admits the `web` and `site` services' previews. CORS is one application-wide policy and admitting the site grants nothing a page without a token could use: bearer tokens only, `allow_credentials` off (§21.7). Sign-in redirects, `CLIENT_ORIGIN` and the bucket's rule name the app only. The values and the Turnstile widget's hostnames are `OPERATIONS.md` §1's; a `web` preview that needs to sign in has its exact hostname added by hand to the staging widget while it is open, and removed when it closes (founder, 2026-12-18).

**Governs.** §19.3, §21.7, §26.2, `eulen/accounts/capabilities.py`, `eulen/accounts/dependencies.py` (`PUBLIC_PATHS`), `eulen/accounts/subscriptions.py` (`PLANS_REUSE`), `eulen/billing/catalogue.py`, `config/base.py`, `tools/bucket_cors.py`.

### 32.127 The academic catalogue: universities, majors and courses are picked, and work is filed by course
**Decision** (founder, 2026-12-20). A student picks their university and major from bilingual lists rather than typing them, and opens any course of any catalogue university — not only their own programme's — in a Courses section separate from the Library. The catalogue is the founders' to supply and is never invented: the backend holds whatever an import loads, and nothing else.

**What was built.** `eulen/accounts/catalogue.py` validates and applies an import file (`python -m eulen.accounts.catalogue import <file.json> [--check]`, `OPERATIONS.md` §8a): universities, each university's majors with their faculty, and each major's courses with their code, plan year and semester where the source has them. A file that contradicts itself or what is curated is refused with every reason, and no gap is filled. A re-import is idempotent: a programme it leaves out is removed, a course it leaves out is withdrawn — kept, so what students filed under it stays — and every free-text university or major an account typed before the catalogue existed is folded onto the curated row that claims its name (`reference.fold`), moving every reference (accounts, memories, corpus documents) in one statement per column, without a context-change stamp, so neither the book ranking nor memory loses the student. A name two curated rows claim is left where it is. The profile takes ids (§5.4), and §32.24 says which a role requires: a major is never held without a university and must be one it offers — a university picked later that does not teach it clears it.

**Filing by course.** Card sets, conversations and deadline-prep tasks carry `course_id`, and Library items `course_ids`, because a file can be in several (§32.135); each list filters by it, which is a course page. A course page offers uploads, the course's card sets and their review queue, its conversations and its exam preparation. A turn about a course is §10.6's `course` scope. Exam preparation is a `deadline_prep` task with a `course_id`, and stays Max-only (§14.1).

**Governs.** §4.2, §5.4, §10.6, §26.2, `eulen/accounts/catalogue.py`, `eulen/accounts/catalogue_router.py`, `eulen/accounts/reference.py`, `eulen/accounts/service.py`, `eulen/knowledge/scope.py`, `eulen/knowledge/library.py`, `eulen/chat/turn.py`, `eulen/chat/conductor.py`, `eulen/inference/context.py`, `eulen/agent/tasks.py`, migration 0089.

**Superseded in part by §32.128** (2026-12-21): the catalogue now ships with the backend, and Courses are for students and lecturers.

### 32.128 Three roles, a bundled catalogue, and context chosen for the person and the message
**Decision** (founder, 2026-12-21). Student, Lecturer and Researcher replace Student and Teacher; setup is §32.24's; the academic data the founder collected is the catalogue; and what someone does must change what Eulen does, not only how it sounds.

**Roles.** §5.5. `teacher` became `lecturer` in place (migration 0090). A lecturer's stored major was cleared, since a lecturer holds none, as was any major held without a university; each clearing is stamped as a change of context (§11.7).

**The catalogue ships with the release.** `eulen/accounts/assets/catalogue/jo/` holds one file per Jordanian university (31 universities, 1,302 programmes, 43,553 courses), built by `tools/jordan_catalogue.py` from the collected datasets, which stay out of the repository. `python -m eulen.accounts.catalogue sync` runs after the migrations of every deploy and loads a release's catalogue once, by its digest. Another country is one entry in `eulen/accounts/countries.py`, a folder beside `jo/`, and its flag in the client.

**What was used, and what was not.** Used: names in the language each was published in, faculties, study plans, prerequisites, credit hours, alternative codes, official descriptions, topics, outcomes, assessment weights, textbooks, and each university's marking regulations. Left out: text the collecting directory wrote itself (summaries, career advice, question sets), because it is not the university's; and admissions, fees, housing, guides and secondary schools, because nothing in Eulen needed them (what a university publishes about studying there came back as context in §32.133, read from its own pages and not from the collected directory). No name is translated and no gap is filled: a course published in one language has one name.

**Context.** §8.3.1. The routing classification lost `is_course_specific`, whose only reader was the nudge §32.24 removed.

**Follow-through on work.** Exam preparation's scheduled steps are written for the role: revision and practice for a student, building and checking the paper for a lecturer; its card sets are made for a student only.

**Governs.** §4.2, §5.4, §5.5, §8.3, §8.3.1, §14.1, `eulen/accounts/countries.py`, `eulen/accounts/catalogue.py`, `eulen/accounts/service.py`, `eulen/inference/audience.py`, `eulen/agent/tasks.py`, `tools/jordan_catalogue.py`, `railway.json`, migration 0090.

### 32.129 Two advisories are accepted in the deployed-set audit until they can be removed
**Decision.** `ci.yml`'s deployed-set audit, and the audit of every group, ignore exactly CVE-2026-137940 (Pillow 13.0.0) and CVE-2026-145808 (transformers 5.16.1), each with its reason beside it. This amends §32.95's "no exceptions at all" for these two alone. Review by **2027-01-22**. Remove Pillow's when a fixed release exists (move the lock to it), and transformers' when the lock moves to 5.25.0 or later. **[DECIDED — founders, 2026-12-22]**
**Update, 2026-12-23.** The lock is at transformers 5.25.0 (PR #202), so its exception is gone and only Pillow's is left.
**Evidence.** OSV published both on 2026-12-22, turning the audit red on an unchanged `main`. CVE-2026-137940: integer division or modulo in Pillow's `ImageMath` can raise a hardware exception, with no fixed release; no installed package but Pillow itself imports `ImageMath`, and nothing under `eulen/` does. CVE-2026-145808: the `transformers serve` command can load a model its pin did not name, fixed in 5.25.0; Eulen never runs that server. The lock reaches 5.25.0 only by moving `huggingface-hub` from 1.33 to 2.8 and `docling-ibm-models` with it, and adding `kernels` and `tomlkit` (`uv lock --dry-run --upgrade-package transformers==5.25.0`), which touches ingestion and is its own change.
**Implementation.** `tests/eulen/test_ci_audit.py` pins both ignores in each audit, their reasons and the review date.
**Ruled out.** (a) Holding the academic-catalogue merge until both are fixed: other work depends on it and neither path is reachable. (b) Ignoring by package: a later advisory would pass unread.
**Governs.** §32.95, `.github/workflows/ci.yml` (`audit`), `tests/eulen/test_ci_audit.py`.

### 32.130 Exam dates are the person's own record, on every plan
**Decision** (founder request, 2026-12-22). A person saves the dates of their exams on every plan, Idle included. Chat knows them, flashcards can be reviewed for them, the Dashboard lists them, and they download as an iCalendar file. Exam *preparation*, the task that works ahead on its own, stays Max's (§32.127).
**Evidence.** Until now the only place for an exam's date was a Max `deadline_prep` task. The Dashboard read active tasks alone, and a one-off task is completed as soon as it has run, a day or more before the exam it prepared for: the exam left the Dashboard just before it was held.
**Implementation.** `eulen/accounts/exams.py` and `exams_router.py` (migration 0092). `upcoming_deadlines` counts a completed preparation until its deadline (§17.1). `exam_queue` orders cards for an exam and leaves FSRS alone (§16.3). `exam_line` tells chat the dates by rule, only where they bear on the message and never in a shared thread (§8.3.1). The file is written by `icalendar`: an all-day event where no time was given, a stable `UID` so importing it again updates the event where the calendar supports that, and no end time, which nobody told Eulen. A date may be from today to three years ahead; one that is not changed is not checked again, so the title of an exam already sat can still be corrected.
**Ruled out.** (a) A weekly planner, availability or automatic timetable: there is no weekly schedule, by the founders' instruction. (b) A calendar subscription address: a link that reads a person's exams without signing in is a credential to issue, revoke and leak; a file answers the request. (c) Filling dates from a university: the catalogue holds none, and a wrong exam date is worse than none. (d) Compressing FSRS intervals before an exam: unmeasured.
**Unmeasured.** Whether the line improves answers. The hold's re-measurement is deferred with §32.128's.
**Governs.** §4.2, §8.3.1, §16.3, §17.1, §26.2, `eulen/accounts/exams.py`, `eulen/accounts/exams_router.py`, `eulen/agent/queries.py`, `eulen/chat/turn.py`, `eulen/inference/audience.py`, `eulen/retention/dashboard.py`, `eulen/workspace/cards.py`, migration 0092.

### 32.131 Courses on the Dashboard, course names in the recap, and the courses a student has worked on come first
**Decision** (founder, 2026-12-22). The Dashboard names the course of each due review and of each deadline; the weekly recap names the courses the week's conversations were filed under; and the courses a student has worked on are listed latest first, so a client puts them before the rest of the study plan.
**What was built.** The Dashboard's `courses_due` reads `workspace.cards.due_by_course` through the `DueCards` port — one definition of "due", so a course's number is its own review queue's `total_due` — and `upcoming_deadlines[].course` reads the task's `course_id`, which `agent_reads().upcoming_deadlines` now carries. `GET /v1/course-activity` reads conversations (`threads.course_id`, archived ones left out) itself and `workspace`'s files, sets and reviews through a second port, `retention.activity.FiledWork`, filled by `workspace.filed_work`. `retention` reaches `accounts.catalogue` for `open_to`, as `agent`, `chat` and `workspace` already do (`pyproject.toml`'s protected-module exceptions); everything here is empty, or `404`, for someone Courses are not for. The recap's `courses` fact defaults to empty and adds a "Courses:" line only when there are some, so the calibration fixtures' requests are byte-identical and no re-measurement is owed.
**Not here: exam dates.** The same instruction asked for exam dates per course on every plan but Idle. A second implementation, free on every plan Idle included, with a calendar file and a review before the exam, was opened at the same time (aimware-ai/eulen-backend#205, §32.130 there). One implementation can land, so this change carries none, and whether Idle records exam dates is the founders' to settle on that one.
**Ruled out.** (a) Ordering `GET /v1/courses/mine` by activity in `accounts`: the work lives in blocks above the kernel, which `accounts` may not read; a separate read keeps the plan in its own order and lets a client choose. (b) `GET /v1/courses/active`: routes match by path before their parameters are validated, so wherever `/v1/courses/{id}` is registered first it would take the request and refuse `active` as a course id.
**Governs.** §17.1, §17.3, §26.2, `eulen/retention/activity.py`, `eulen/workspace/filed_work.py`.

### 32.132 The study loop: a course followed everywhere, practice brought into chat, Teach-back, and Writer both ways
**Decision.** Eight changes the founder asked for, one decision because each closes a gap between surfaces that already existed. **[DECIDED — founder, 2026-12-22]** for what is built; the choices below are **[DERIVED]**.
1. **Course context.** A run started in a conversation is told that conversation's course (`agent/context.py`, `audience.brief`); a conversation opened on a course's Library items is filed under that course; a card set takes its source's course unless one is sent.
2. **A limit said first.** `UsageResponse.message_block` (§18.8).
3. **Asking for a correction, asking for practice.** `purposes_of` reads more of the ways either is asked in English and Arabic, still by rules (§32.30).
4. **Practice results in chat.** In a student's own private conversation about a course, a message about an exam is given up to five questions whose latest answer in that course's sets was wrong (`chat/workspace_reads.py`). Never in a shared conversation, never for another role, never without a course.
5. **Teach-back**, the study-method category's one skill, for chat alone (§15.6).
6. **Starters by course** are the client's (`eulen-frontend` `docs/design/46-courses.md`, CR10).
7. **An answer kept in Writer** (§16.2).
8. **A Writer document as a source** (§10.6).

**Shape.** `chat` may not import `workspace`, so it states what it reads (`WorkspaceReads`) and the composition root supplies it (`workspace/chat_reads.py`).
**Not measured.** The hold record was measured before these changes, so a turn may be held short and the difference is debited at settlement (§18.6); whether answers improve has not been measured.
**Ruled out.** (a) Other study methods beside Teach-back: none was asked for, and each lengthens the menu every turn pays for. (b) Indexing Writer documents for retrieval: a document changes with every save, and the student names the one they mean.
**Governs.** §8.3, §10.6, §15.6, §16.2, §16.3, §18.8.

### 32.133 What a university publishes is context, chosen for the message
**Direction** (founder, 2026-12-22): the value of this data is in feeding it to the model, not in another page for the person; make it complete, accurate and current, start from the broken links, and use it to raise context assembly and attention.

**The data.** 1,375 rules and services, 1,127 dates and 312 official pages of the 31 bundled universities, from their own regulations, calendars, handbooks and service pages, read in December 2026 and stored as `handbook` in each file. Every claim was checked mechanically against its source's text (its quote is in the source, its numbers and days are in its quote), or, where the source is a scan, transcribed from the page image. Links that were dead, truncated or an archive's copy were replaced and every link was requested. Marking rules were re-read against the current regulations at the same time: Al-Balqa's letter points changed from 2025/2026, and Jadara marks in points for everyone admitted since 2020/2021. `OPERATIONS.md` §8a says how to refresh it.

**Known gaps.** The University of Jordan and Jordan University of Science and Technology refuse automated requests for their regulations; this was not worked around, so their rules are absent and the model is told so. Per-course final timetables sit behind each university's login.

**Rejected.** *Always in the profile*: 50 facts are 3,000 tokens on every turn, to answer one in fifty. *As passages in the library*: retrieval ranks them against the corpus and cites them as sources, and a deadline has to be read against today, which a passage cannot. *A tool the model calls*: chat calls none, and a model that does not know it lacks the rule does not ask for it. *A second model call to classify*: a cost and a delay on every turn.

**[DECIDED — founder, 2026-12-22] The fixed rules stay.** They reach four in five of unseen questions. The alternative was one more field in the routing classification's answer (about 40 tokens), which would change the router's prompt and need a paid measurement.

**[DECIDED — founder, 2026-12-22] Cost and upkeep.** The paid re-measurement this change calls for is postponed (`eval/economics/holds/deferred_remeasurement.json`). The developers update the universities' calendars every year (`OPERATIONS.md` §8a).

**Governs.** §4.2, §8.2, §8.3.2, `eulen/accounts/handbook.py`, `eulen/accounts/catalogue.py`, `eulen/inference/campus.py`, `eulen/inference/context.py`, `eulen/chat/turn.py`, `eulen/knowledge/sources.py`, `tools/campus_eval.py`, `tools/jordan_catalogue.py`, `eval/campus/`, migration 0093.

### 32.134 Cards are made from the whole source, an exam is prepared for in several runs from its course, and a course says what to do next
**Decision** (founder instruction, 2026-12-22). Flashcards are made from the whole of a file, not its first 40,000 characters. Exam preparation uses the course's topics and how it is assessed, and runs several times before the exam instead of once, a day before. A course page can show how many cards are new and where the student was reading, and a course the student set a task for counts as one they work on. The numbers and mechanisms below are engineering's choices under that instruction, not the founder's; the founder approved the week's preparation of up to three charged runs the same day.
**Cards.** One call reads up to the context budget less the prompt around the source. Beyond it, `card_generation._sections` halves the text at its own paragraph ends until every part fits, losing no character but blank space; each part is asked for its share of the cards, rounded up, so never fewer than one; and one call over all of them, numbered, chooses at most the number asked for. That one step settles repeated questions, the title, and more sections than cards. Section calls run side by side and a failure cancels the rest. The claim lease on an `Idempotency-Key` is 65 minutes: a selection, the sections and the choice, each to its own timeout, inside the hold's two hours. A task's own flashcards stay one call, because what they read is the passages its retrieval kept.
**Preparation.** §14.2 states the ladder. The rungs are the lead presets that already existed, so no new vocabulary and no migration. Twelve hours is the least distance between a late start and the next rung: closer, a student would pay twice for one increment. `inference.audience.course_lines` is the one description of a course, so a conversation and a preparation never disagree about it.
**A course's next step.** `total_new` is the sum of the sets' `new_count`, by the same definition. The reading position passes over a file left on its last page, since continuing it would open a page with nothing after it. Course activity adds the student's own tasks, by when each was made or last rescheduled (a cancelled one left out), through `AgentReads.last_scheduled_by_course`; a run is Eulen's act and never counts, and neither does a card set a run made. For that, `scheduled_tasks.rescheduled_at` now also marks a one-shot task's moved deadline or lead; a task without a rule has no anchor for it to move.
**Accepted consequence.** A week's preparation costs up to three runs where it cost one, each held against the window when it comes. A file several times the context budget costs what reading it costs. A conversation filed under a course still counts by its last activity (§32.131), and an increment a run posts into it is activity, so a preparation keeps its own conversation's course recent. Prompts grew in `eulen/agent/tasks.py` and `eulen/workspace/card_generation.py`, which the economics calibration watches; the founder postponed measuring again (2026-12-22).
**Ruled out.** (a) Retrieving the best passages of a long file instead of reading it: the instruction is the entire file. (b) Refusing a file with more sections than cards, or merging sections past the budget: the first turns a book away and the second does not fit. (c) Dropping near-duplicates by a similarity threshold: two questions differ by one word that matters; exact repeats are dropped in code and the rest is the choosing call's judgement. (d) Storing the rungs as rows or a rule: they follow from two columns, and a second copy could disagree. (e) A synthesized recurrence rule for the ladder: 7, 3 and 1 days is not a recurrence.
**Governs.** §14.1, §14.2, §16.1, §16.3, §26.2, `eulen/workspace/card_generation.py`, `eulen/workspace/reading.py`, `eulen/agent/tasks.py`, `eulen/agent/queries.py`, `eulen/retention/activity.py`.

### 32.135 A file can be in several courses, and reviewing cards counts towards the streak
**Decision** (founder, 2026-12-22). A file may belong to more than one course at once. Reviewing flashcards counts towards the study streak. Decided the same day: the economics re-measurement stays postponed, a week's exam preparation may use up to three charged runs (§32.134), and the evidence gold set is not to be completed.
**Files.** `library_items.course_ids` replaces `course_id`: the courses the item is in, each once, at most twenty. Each course's page lists it, its place there can be continued, a turn about any of its courses reads it, and it makes each of them recent. Courses are added and removed one at a time under the row's lock (`PUT/DELETE /v1/library/items/{id}/courses/{course_id}`), so two windows filing one file cannot undo each other. Uploading a file that is already in the Library still answers with it as it is; the client adds the course. Card sets, conversations and tasks stay in one course.
**What a file in several courses says about a course.** Nothing on its own. A conversation opened from files is filed under the one course they all share, and under none where they share several (`knowledge.scope.course_filed_under`); cards made from a file take its course only where it has one (`library.sole_course`), unless the request names a course.
**The streak.** A saved review queues `record_card_review`, which counts the cards answered on that local day into `daily_activity.cards_reviewed`, beside `turns`, and tells a milestone as an answered message does. The count is read through `retention.streak.ReviewedCards`, which `workspace` fills (D3(a)). Any saved review counts, right or wrong. Days before migration 0095 keep the rule they were counted by. Deleting a set later does not take back a day. The Dashboard's study days and the weekly recap read the same roll, so a week studied on cards alone has a recap; it names the cards reviewed, and messages only where there were some.
**Accepted consequence.** A subscriber who only reviewed cards in a week now gets a recap, which is one more small platform-paid call (§18.9 Group A).
**Ruled out.** (a) A join table: the list is only ever read with its item, and courses are withdrawn rather than deleted, so its foreign key would guard nothing. (b) Sending the whole list on `PATCH`, as tags are sent: a stale window would silently take a file out of a course. (c) Adding reviews into `turns`: the recap calls that number messages. (d) Counting past reviews: it would change streaks students have already been shown.
**Governs.** §4.2, §16.1, §16.3, §17.1, §17.2, §17.3, §26.2, `eulen/workspace/library.py`, `eulen/workspace/library_router.py`, `eulen/workspace/cards.py`, `eulen/workspace/cards_router.py`, `eulen/knowledge/scope.py`, `eulen/knowledge/library.py`, `eulen/retention/streak.py`, `eulen/retention/jobs.py`, `eulen/retention/recap.py`, migration 0095.

### 32.136 A card says why, and where; what was missed can be practised, and exam preparation starts from it
**Decision** (founder, 2026-12-22). Flashcards are made from chosen pages; every generated card carries its reason, its page and its source; missed cards are reviewed on their own and feed exam preparation; one card can be added while reading, edited or removed; and key terms are studied as cards.
**What was built.** Migration 0094: `cards.explanation`, `source_quote`, `source_page`, `source_title`, `source_document_id`; `card_sets.source_first_page`, `source_last_page`; `card_set_kind` gains `terms`. All nullable, nothing backfilled: a set made before it has no reasons and no pages, and says so by carrying neither.
- **Evidence is found, not claimed.** `card_material.Material.evidence` looks a card's quotation up in the text the call read, in `knowledge.text.selection_form` (spacing, ligatures and line-end hyphens aside, the same characters in the same order), and takes the page from the chunk it opens in. Words found on more than one page name none, because a heading is in the contents list too. Words that open on one page and end on the next are given the page they open on, and a paragraph that runs over a page break belongs to the page it starts on, as everywhere a page is read from a chunk (§10.12). A quotation outlives an erased source as `document_citations` do: it is the student's content. This is §10.12's rule applied to cards.
- **Missed** (`GET /v1/card-reviews/missed`, `?course_id=`) is every card whose latest answer was wrong, most recent first, with the total. The latest answer decides, so a card answered right since leaves the list. It is a reading of `card_attempts`, not a second schedule: practising one is an ordinary `POST /v1/card-reviews`, and FSRS alone says when it is next due.
- **Exam preparation reads the ten most recently missed questions** of the task's course, for a student's own private task only: a thread a group reads is told nothing of what one member got wrong, and a task about no course has no way to choose among subjects. A run that retrieved nothing makes no cards, because a card nobody can check against anything is worse than none.
- **One card at a time.** `POST` adds one, with `passage` naming the words of an open file it was made from, looked for there by the rule that saves a passage (`library.find_in_file`); words the file does not hold are refused and nothing is written. `PUT` changes the wording and keeps the schedule and every past verdict. `DELETE` removes one and keeps past scores; a set's last card is removed with the set.
**Ruled out.** (a) A stored page the model states: it is right often enough to be believed and wrong often enough to mislead. (b) A glossary table of its own: terms would need a second review surface, schedule and export for what a flashcard already is. (c) A `focus` topic on generation: retrieval would choose passages by a word, and the student already names the pages. (d) A count of how many cards are at each stage of learning: the flashcards design shows due, new and the next date only (`28-flashcards-architecture.md`, F7).
**Since decided.** Whether reviewing cards counts as a study day for the streak (§17) was left open here; it does (§32.135).
**Governs.** §16.3, §14.1, §26.2, `eulen/workspace/card_material.py`, `card_generation.py`, `cards.py`, `cards_router.py`, `eulen/agent/tasks.py`.

### 32.137 A reference can be looked up, written and corrected; an exam says what it covers
**Decision** (founder, 2026-12-23). A student enters a DOI or a web address and gets the reference's details, can correct the details of any reference, and loses none of them on export. An exam may say what it covers. A missed card shows what was answered last time and how often it was missed.
**References.**
- **Looked up, then checked, then saved.** `POST /v1/references/lookup` saves nothing: a registrant's record can be wrong and a page's tags often are, so the student sees the fields before they are kept. A lookup that finds nothing answers with its reason (`not_recognised`, `not_found`, `unavailable`), and the same form takes the reference by hand. "The registrant did not answer" is never reported as "no such work".
- **A DOI is asked of its registrant**, Crossref then DataCite, through the pacing gate (`external/works.py`). An address is read for a DOI first; a page without one is described by its own tags as a web page. Pages are read through the fetch ladder's free rung only, so a lookup costs nothing and passes the same address guard, throttle and block gate as every other fetch.
- **One shape** (`ReferenceFields`) for what a lookup finds, what is added and what is corrected, and one write path (`service.save_entry`) with the imports, so a reference is recognised as already there by the same rule. `vendor` is null for one the student added.
- **A correction is not undone by a sync**, because a sync skips a record it already has, whatever the student has corrected since (`service._known`). What the source sent stays in `raw_metadata`, and a corrected DOI decides again whether the reference is labelled a preprint. The passage the reference is found by is superseded and rewritten.
- **Fields.** Migrations 0096 and 0098 add `volume`, `issue`, `pages`, `publisher`, `place`, `edition`, `editors`, `published_on` and `accessed_on`; every importer fills them and both exports write them. `published_on` is text because a date may be known only to its year.
**Exams.** `exams.covers` (migration 0097) is the student's own words, at most 300 characters. Chat is told it with the exam's date, cut at 160 characters, and the calendar entry carries it.
**Missed cards.** `GET /v1/card-reviews/missed` adds `last_answer`, `answered_at` and `times_missed`, read from the answers already kept.
**Ruled out.** (a) Saving on lookup: it would file a wrong record the student never saw. (b) A paid fetch rung for a page the free one cannot read: typing a title costs less. (c) A new value in `reference_manager_vendor` for the student's own: the routes that take a vendor would then accept it.
**Governs.** §16.1, §16.3, §16.4, §26.2, `eulen/knowledge/external/works.py`, `eulen/workspace/reference_fields.py`, `eulen/workspace/reference_manager/`, `eulen/workspace/bibliography.py`, `eulen/accounts/exams.py`, migrations 0096, 0097 and 0098.

### 32.138 What a student could not answer in a conversation is kept, as a card they missed
**Decision** (founder, 2026-12-23). Questions a student answers wrongly in a conversation, and concepts they could not explain, can be saved, become flashcards, count towards the course's next step and show how often each was missed. Teach-back follows the course's objectives.
**One record of mistakes, and it is the one there was.** A mistake is a card whose latest answer was wrong. Saving one from a conversation makes a flashcard, in that conversation's own set, whose first answer is what the student wrote there. It is then already in the missed list and its repeat count, the course's next step, exam preparation and what a chat about an exam is told, and it is scheduled for review like any other.
- **Found when the student asks, in one call** (`workspace/conversation_review.py`), over what is new since the last saved review, and charged as making cards is. Nothing runs on each message and nothing is spent unasked.
- **Proposed, then confirmed.** The call saves nothing; the student corrects the list and saves what they agree with. Each proposal carries the student's own words, looked for in the message it names, and is dropped where they are not there.
- **A repeat is counted on the card it repeats.** The call is shown up to 40 questions the student has missed in the course or the conversation. A saved review is kept under the message it ended at, so the same words are never counted twice.
- **Private conversations of the student's own only.** A shared one holds several people's answers.
**Objectives.** A student's turn about a course is told what its university says they should be able to do by the end, where it publishes that, and teach-back holds an explanation to it. Few courses have published objectives; where there are none, nothing is said of them.
**Ruled out.** (a) A table of mistakes: every surface that reads what was missed would then read two. (b) Judging each answer as it is sent: a charge on every message, and a verdict the student cannot correct. (c) Saving without asking: a wrong verdict would enter the student's schedule unseen.
**Governs.** §5.5, §15.6, §16.3, §26.2, `eulen/workspace/conversation_review.py`, `eulen/workspace/cards.py`, `eulen/workspace/cards_router.py`, `eulen/inference/audience.py`, `eulen/services/skills.py`, migration 0099.

### 32.139 Eulen can read what a student wrote and say what to change, without changing it
**Decision** (founder, 2026-12-23). Writer has feedback beside drafting: against the assignment's own instructions or rubric, criterion by criterion, quoting the student's sentences, and comparing a revised version with the one before.
**What was built.** `workspace/feedback.py` and `document_feedback` (migration 0100).
- **It has no way to write.** What the call answers with has nowhere to put a rewritten sentence, and what is kept is a row beside the document. A student who wants a change asks for a draft, which they review.
- **Levels, not marks.** Eulen has not seen how the marker will weigh the work, and a number would be believed.
- **Every quotation is the document's own.** The words a point names are looked for in the text that was read, by the rule a card's are (§32.136). Words that are not there are dropped and the point is kept without them.
- **One version, and what changed since.** A row names the version and revision it read. The next reading asked with the same instructions and rubric is told what was said before and which quoted words are still there, which is found by looking; each criterion's earlier level is read from the earlier row.
- **Kept only if it was given.** The row is written before the call, so a retry finds it, and is removed if no reading came of it. Nothing is charged for one that could not be kept.
**A defect found and fixed.** A draft whose call failed at the provider left its request pending, so asking again under the same key was refused for an hour. The request is now set aside when no answer came.
**Ruled out.** (a) A mark out of a hundred. (b) Comments anchored in the content: the document would then change by being read, and every export would have to remove them. (c) Feedback as a kind of proposal: accepting one writes.
**Governs.** §16.2, §18.5, §26.2, `eulen/workspace/feedback.py`, `eulen/workspace/drafting.py`, `eulen/workspace/writer_router.py`, migration 0100.

### 32.140 References are written in a chosen style, in Writer and ready to copy
**Decision** (founder, 2026-12-23). A student can copy a finished citation, cite their references in a document, and keep a formatted bibliography in it in the style they choose. A draft can be written from their own sources.
- **By rule, from published styles.** `workspace/citation_styles.py` writes APA, MLA, Chicago, Turabian, IEEE and Harvard with `typst`, whose bibliography engine reads the Citation Style Language's own style files. A model would get punctuation wrong in a way a student could not see. `typst` is Apache-2.0; the style files are CC BY-SA 3.0 and are used unmodified. Every field is escaped before it is set, and the compiler sees only a folder made for that call.
- **The document holds the result and what it came from.** A cited run and a bibliography entry carry the reference's id beside their words, so a style change rewrites them, an export needs no lookup, and a document stays whole when a reference is removed. A new reference must be in the student's Library; one already in the document may stay after it is removed.
- **Drafting from sources** (`workspace/writer_sources.py`). The passages come through the student's own retrieval, with its gates. The model names a passage by a small number that Eulen maps back, so it can only cite what it was shown. A quotation its passage does not hold is taken off and the sentence stays, plainly uncited.
**Ruled out.** (a) Formatting in the client: the exports and the Library would each need their own copy. (b) Rendering the bibliography only on export: a student checks it before handing it in.
**Governs.** §16.1, §16.2, §16.4, `eulen/workspace/citation_styles.py`, `eulen/workspace/writer_sources.py`, `eulen/workspace/writer_content.py`, `eulen/workspace/export/`.

### 32.141 Documents belong to courses, recordings can be played from a sentence, and what was removed can be found
**Decision** (founder, 2026-12-23).
- **Documents** take one course, as a card set does (migration 0100), and count as the course's own work. An answer saved from a conversation is filed under that conversation's course. Filing is not an edit: it makes no version, and is allowed where a plan no longer admits editing.
- **Recordings.** `corpus_chunks.starts_at_seconds` (migration 0101) is when a recording reaches a passage, taken from the segments the transcription answers with. The gateway documents them for `verbose_json`, which Eulen already asks for, and sends them only where the provider it routes to does; the shape is tested against that documentation and has not been seen from the live service. Segments that do not match the transcript's words are not used. A recording read before this has no times, and is not read again because that would be charged.
- **What was removed** is listed for Library items and documents, at most 100 of each, and restored by the routes that already undo a removal.
- **One search.** Chats, Library items, documents and card sets each answer `query`; the client asks all four and shows them together. No fifth index is kept.
**Ruled out.** A folder tree (§16.1's decision), and a document in several courses: an essay is written for one.
**Governs.** §7.6, §16.1, §16.2, §16.3, `eulen/knowledge/ingestion/transcribe.py`, `eulen/workspace/library.py`, `eulen/workspace/writer.py`, `eulen/workspace/filed_work.py`, migrations 0100 and 0101.

### 32.142 Reading counts, one rule for a stopped answer, a record of study days, earlier recaps, and a reminder at the student's own time
**Decision** (founder, 2026-12-23). Students with no Dashboard get no streak notifications. A stopped answer counts by one rule everywhere. Reading study material counts towards the streak. A student's longest streak, study days and milestones are kept. Past recaps can be read and one can be shared without exposing a conversation. Students choose when to be reminded to study. The study-day chart and the recap use the same weeks. The numbers and mechanisms below are engineering's choices under that instruction, not the founder's.
**Streak notifications.** §17.4 states the rule. It is decided by the plan's Dashboard, not by the name Idle, so a paused plan follows it too. Rows are hidden, never deleted.
**A stopped answer** counts where any of it was shown. The conductor already queued it by that rule and the roll then dropped it, so a student who stopped an answer they had read lost the day. Past days are not counted again.
**Reading.** `page_reads` holds each page a student has read in their own files, once, with when it was last read by the server's clock: a device's own time could otherwise make a day in the past. The write that saves a reading place adds the page and queues `record_reading`. **Three different pages in a day are a day of study** (`streak.READING_PAGES`), across all files; fewer leave no mark on the roll, because opening a file is not studying. `retention` counts through the `PagesRead` port, which `workspace` fills (D3(a)). The recap names the pages; that is one more line, about six tokens, in the recap's prompt, and only in a week with some.
**The record** is derived from `daily_activity`, which is permanent, and not stored beside it. The streak's 400-day lookback is gone for the same reason: the current run could otherwise be shorter than the longest.
**The reminder.** One sweep every five minutes (`send_study_reminders`) asks, time zone by time zone, who chose a time in the last fifteen minutes. The notification's occurrence is the local day, so an overlapping or retried sweep sends one. A time needs a known time zone and is refused without one.
**Weeks** are Monday to Sunday for both the chart and the recap.
**Accepted consequence.** A file of one or two pages cannot make a day alone. A reminder can be up to five minutes late, and a sweep missed for over fifteen minutes sends nothing rather than something late. A subscriber who only read in a week now gets a recap, one more small platform-paid call (§18.9 Group A). The recap job still runs at Monday 00:00 UTC, before Sunday has ended west of UTC.
**Ruled out.** (a) Counting time spent reading: it needs a timer the client reports, and an open tab is not reading. (b) Counting one page: opening a file saves one. (c) A scheduled row per student for the reminder: every change of time or time zone would have to move it. (d) Storing the longest streak: a second copy could disagree with the days. (e) Drawing the shared card on the server, or giving it a public address: a link outlives the wish to share it. (f) A reminder that mentions the streak: §17.2 rules out pressure about a day not yet studied.
**Migration.** 0102: `page_reads`, `daily_activity.pages_read`, `users.study_reminder_time` and its partial index, and the `study_reminder` category.
**Governs.** §4.2, §16.1, §17.1, §17.2, §17.3, §17.4, §25.4, §26.2, `eulen/retention/streak.py`, `jobs.py`, `recap.py`, `dashboard.py`, `router.py`, `eulen/chat/models.py`, `eulen/workspace/reading.py`, `library_router.py`, `eulen/services/notifications.py`, `copy.py`, `eulen/accounts/router.py`.

### 32.143 A study session from what Eulen already keeps, reminders in the calendar file, and card sets shared with a group
**Decision** (founder, 2026-12-23). Three additions built on what exists: a session for a few minutes of study, exam reminders in the calendar, and card sets shared with a study group. The mechanisms below are engineering's choices under that instruction, not the founder's.
**The session** (§16.3) is composed on each read from the exam, due and missed queues and the reading place, and stores nothing. It says what order to study in and never how many cards fit in the time: how long a card takes is not known, and a guess would be shown as a fact.
**Calendar reminders.** Each exam in `calendar.ics` carries two alarms, a week and a day before, at the exam's time or at 09:00 where it has none. One already past is left out. They ring in the student's own calendar, on every plan, and raise no notification of Eulen's (§17.4).
**Shared card sets** (§16.5.2). A share is a row beside the set and a member studies a copy.
**Accepted consequence.** A calendar imported before an exam's date changed keeps the old alarms until it is imported again, as it keeps the old date. A member who wants the owner's later cards takes another copy. Many cards for near exams can fill a session before those due elsewhere are reached; the due review still has them.
**Ruled out.** (a) A timer that promises a number of cards. (b) A countdown timer on its own: every phone has one, and it does not say what to study. (c) Members studying in the owner's set. (d) A live link between a copy and its original. (e) Showing a group the source of a card: it is a passage from a private file. (f) A calendar subscription address: it would be a link that reads a student's exams without signing in.
**Migration.** 0103: `study_group_card_sets`, `study_group_events.card_set_id`, and two `study_group_event_kind` values.
**Governs.** §4.2, §16.3, §16.5.2, §26.2, `eulen/workspace/study_session.py`, `cards.py`, `cards_router.py`, `reading.py`, `eulen/accounts/exams.py`, `eulen/agent/study_groups.py`, `router.py`, `runtime.py`.

### 32.144 Eulen can say how Eulen is used
**Decision** (2026-12-23, engineering's under the founder's instruction to close what a comparison with another product's help page showed).
- **The answer is in the conversation.** A question about using Eulen is answered where it is asked, from §8.3.3, not from a help centre a person has to find.
- **A person can be reached.** The words "contact support" were shown with no address anywhere in the product. The address is `support@eulen.ai`, in Settings (`eulen-frontend`, `23-settings-account.md` §4.8) and in what the model is told.
**Rejected.** *A line in the system prompt*: every turn would carry what one in hundreds asks, and the cached prefix would change with each renamed button. *A page of questions and answers*: a second copy of the interface to keep true, for what one sentence in the conversation answers. *A chat with a person, a feedback board*: each is a promise of someone's time that no one has made.
**Cost.** No call is added. `eval/economics/holds/deferred_remeasurement.json` lists the module; nothing was measured, and how much better the answers are has not been measured either. What is tested is which messages are told what, in both languages.
**Governs.** §8.3.3, `eulen/inference/guide.py`, `eulen/chat/turn.py`.

### 32.145 An institution can add seats during its term, and replace a lost key list
**Decision** (founders, 2026-12-21, recorded with the Institutions page in `eulen-frontend`; built 2026-12-23). An institution writes to Eulen for more seats and gets new keys, which end on the same date as the rest. A student who leaves keeps the seat until the term ends, and it cannot pass to another. The mechanisms below are engineering's.
**The new total, not the number to add.** A repeated or replayed "add twenty" would sell forty seats. A stated total finds the pool already that size and does nothing.
**A lost list is answered with new keys.** Only hashes are kept, so the old ones cannot be shown, and an institution that lost them had paid for seats nobody could use. The old keys stop working in the same write. Replacing can be limited to what one provisioning or addition minted, so a list that never arrived does not stop keys students already have.
**A provisioning can name its institution's id.** Left out, the id is only in the answer: an operator who lost it could neither reach the institution nor ask again without selling a second pool. A repeat under the same id is refused.
**Each part of a pool keeps its own price.** `institutions.seat_count` is now the running total, so the count and discount of every provisioning and addition are on its event.
**An operator acts, not the institution's admin.** Sales are assisted (§19.6) and the founders send both requests to `institutions@eulen.ai`. A route for the admin account would also make one stolen session enough to take every unused key.
**Accepted consequence.** The previous release shows both events as `unknown`. What a seat added part-way through a term costs is agreed in conversation; nothing here computes it.
**Ruled out.** (a) A term of its own for added seats: the sweep, the renewal and the usage view rest on one date per institution. (b) Lowering the count, and releasing or reassigning a seat, by the decision above. (c) Keeping keys readable, so a list could be sent again: every copy of the database would then hold free plans.
**Migration.** 0104: `institution_events.seats` and `.discount`, their checks, and two `institution_event_kind` values.
**Governs.** §19.6, §26.2, `eulen/accounts/institutions.py`, `eulen/billing/admin.py`, `eulen/analytics/account_export.py`.

### 32.146 A plan says what it costs a month, and what each tier's allowance is
**Decision** (2026-12-21, frontend request under its authority to enhance this backend). The marketing site's plan comparison needs two facts `GET /v1/plans` did not carry, and must not work out either itself.

**What was built.**
- **`monthly_equivalent` on every plan** (`PlanResponse`), from `Price.monthly_equivalent_usd` (`eulen/billing/stripe_gateway.py`) through `PlanOffer`, exactly as `daily_equivalent` travels: a yearly price over twelve months (`MONTHS_PER_YEAR`), a monthly price as itself, rounded half-up to the cent for the daily figure's reason. $89, $179 and $359 a year are 7.42, 14.92 and 29.92 a month. A unit conversion, not a discount: what paying yearly saves is not this figure.
- **`allowances` on `PlansResponse`** (and so on `CapabilitiesResponse`): for each tier, `windows` — its `tier_limits` row is its limit — or `free_session` — one free session per account under the lifetime dollar cap (§32.110), with windows that are not its limit. Idle is the only `free_session` tier. Before this, a client reading `tier_limits` alone would show Idle's 1,500-credit general window as an allowance larger than Plus's, which is false. `tier_limits` is unchanged and still lists Idle's windows; its description now says they are not Idle's limit.
- **One source for which tier has the free session**: `allowance_kind` (`eulen/accounts/entitlements.py`), beside `FREE_SESSION_ACTIONS`. `permits` holds a free-session tier to the session's actions through it, and the endpoint publishes it, so the published kind and the gate cannot disagree.

**Compatibility.** Additive: two new fields, nothing removed or renamed.

**Governs.** §19.3, §26.2, `eulen/accounts/capabilities.py`, `eulen/accounts/entitlements.py`, `eulen/accounts/subscriptions.py` (`PlanOffer`), `eulen/billing/catalogue.py`, `eulen/billing/stripe_gateway.py`.

### 32.147 An uploaded file is read and drawn outside the worker's own process
**Decision** (engineering, 2026-12-24). What an uploaded PDF, Word file, deck or workbook does to its reader happens in a child process, as it does for a fetched page (§32.82), with a deadline and a memory limit. Sanitising a PDF, measuring its pages and drawing its scans take a new process each, four at a time for one worker: half an hour, and 4 GB with ten times the file's size besides, since `pypdf` takes nine to clean a scanned book. Three parsers keep theirs: Docling with its models for PDFs, which take nine seconds to load and a gigabyte to hold (ten seconds for each page a PDF may have, and 8 GB); Docling for Word files and slides; and `openpyxl` for workbooks. Docling is still called as a library (§32.12), and its models still load at start (§32.89). A file whose job gives up is let go of within about a second.
**Evidence.** docling-parse and PDFium are native code, given a stranger's file. Of 24 small files made to be awkward, two end the process docling-parse runs in (drawings that contain themselves or each other, under a kilobyte each), and five keep one library or both busy for minutes or for ever: drawings nested tenfold, a pattern that paints itself, a picture drawn a hundred thousand times. In a worker the first ended every job it had, and then those of each worker that took them up again; the second kept the lock every later page waits for. All seven are now refused, and nothing else in the process waits for them. A file can also unpack: 57 KB of Word file asked for more than 4 GB, half a megabyte of another became 105,000 passages, 9 MB of PDF, a million objects, took `pypdf` 2 GB to sanitise, and 10 KB of PDF earned 400,000 lines of log. A call now sends back a thousand of its log lines at most, and an eighth of its memory in all. What a file was read into is let go of before the next one comes: Docling catches its own want of memory, the exception kept all it had made, and the next person's ordinary Word file was refused. Trying a file first is not enough to let Docling have it in the worker: a font's map to Unicode that lists half a pair sends docling-parse past the end of it, which ends the process on some readings and not on others.
**What it costs.** Starting a child takes 1.5 seconds for docling-parse and 0.7 for `pypdf`, once a file, and half a second for PDFium, once every eight scanned pages. Over the 1,141 pages of 19 public PDFs every page is measured as before and takes the same route, in 152 seconds where it was 143: making only what is measured into Python objects pays for the rest. Sanitising them takes 39 where it took 26. The slowest page took 1.2 seconds. Docling gives the same document from its own process, in the same time, and the memory it holds is that process's: on a developer's machine the one that asks holds 47 MB where it held 1.2 GB.
**Why a PDF is drawn before Docling has it.** Docling's process takes one file at a time, so a page that takes for ever would keep everyone else's waiting. Reading a file alone does not find such a page: one was read in a third of a second and never drawn. A file without text goes to OCR, never to Docling, and is not drawn twice.
**What Docling is not given.** Any part of a Word file or a deck that is not XML. The others it reads are pictures, and it decoded each one and encoded it again, for a document that keeps none: a deck with twelve photographs took 24 seconds and half a gigabyte, and 53 KB that draw one picture 2,000 times would have taken an hour. Each is now a dot to it, whatever the file calls it, the document is the same, and the deck takes a tenth of a second.
**Accepted consequence.** Docling reads one PDF at a time, about a second a page and nine where every page is a table (on a developer's machine), so a long one, or one made to stay just inside the limits, keeps that worker's other PDFs waiting, for the hour its job has at most. After a file that ended the process, the next one waits for the models to load again. A PDF with its own text may be refused for want of memory from about 500 MB on, which no upload reaches; a scanned book is never given to Docling.
**Governs.** §7.6, §21.4, §21.6, §32.89, `eulen/knowledge/ingestion/apart.py`, `eulen/knowledge/ingestion/pipeline.py`, `eulen/knowledge/ingestion/runtime.py`, `eulen/knowledge/ingestion/structural.py`, `eulen/knowledge/external/reader.py`.

### 32.148 Thirteen questions a review of the whole backend left for the founders
**Decision** (founder, 2026-12-25). The reviews of 2026-12-24 (#225, #226) fixed what they could and left thirteen questions that were not engineering's to settle. All were answered together. Each rule stands in the section named with it, and this record keeps the reasons. The mechanisms are engineering's.
**Uploads have a limit of their own, ten at once** (§18.5). A file being sent or read was one of the three actions a student may have running, so a fourth attachment was refused, and so was the message about three files still being read. Ten is as many as one message carries. A balance goes no further below zero for it, because each step of reading a file is held at the most it can cost. One student can now keep more of the reading workers busy.
**A file removed from the Library stops counting** (§4.6, §18.11). It is kept, so a full allowance could never be emptied, only refused. The space is still paid for ($0.015 a GB-month), and somebody who keeps uploading and removing can pass 5 GB. A file sent in chat keeps counting: it stays in the student's own material, and nothing takes it out yet.
**A device is asked for the check after three accounts in a day, and refused after fifty** (§6.3). The web app now sends the signal, which it never did, so the check had never run for a browser. Identical devices give one signal, and the open-source reader puts its own certainty between 0.3 and 0.6, so refusing after six would have refused a class in a computer room. Being asked is not held against anybody. `TURNSTILE_SECRET_KEY` has to be set on `api`, or the fourth person cannot pass the check.
**Only a newer token changes the address** (§5.2). For the hour an older token lives, another device could put the previous address back on emails, seat lists and checkout.
**The guidelines name Plus as the plan to highlight.** `CLAUDE.md` and `AGENTS.md` still said Pro, against the decision of 2026-12-19.
**A question may reach all five sources** (§10.1.1). With a ceiling of three, a question that needed papers could never reach the web, because the first two are always asked. Of 211 recorded questions, 19 stopped there. Only a question still short of passages goes further.
**A question in another language is also searched in English** (§10.5). An Arabic question shares no word with an English page, so meaning alone had to reach 0.764 where 0.42 is the floor. The router's English words are what it is matched by, so no call is added and the floor stays. On the recorded vectors no English passage is let in for any of the 105 Arabic questions it does not answer, and a right one needs a likeness of 0.55 or less in nine cases of ten.
**Slide notes are read, comments are not, and the file says so** (§7.6). Notes often hold the substance of a lecture. A comment is what somebody said of the file, under their name. What an author hid, slides and paragraphs, is read as a PDF's hidden text is (§32.85).
**A sync says when it could not be saved** (§16.1). Reading a library and failing to store it on every attempt left the last good result showing.
**The update bot is told the limits that still hold** (`.github/dependabot.yml`). One of three had been lifted already. `python-dateutil` and `openai` need a newer release of the package that limits them, so each goes with its own change.
**The two columns read once per deleted passage are indexed**, `message_citations.chunk_id` and `document_citations.chunk_id`. The daily clean-up read both tables in full for each of up to a thousand passages. The other two columns that name a passage are read once per clean-up and stay as they are.
**A long message is searched for by what it is about** (§10.7.3). Its first eight words are as often what the student is writing for as what they ask.
**Every merge runs the whole suite, and the paid tests run by hand** (§29.3). Merges skipped the gate to avoid one paid module, and with it the storage tests and the coverage floor. The paid module has a workflow of its own, because GitHub takes no more than 25 inputs for one and `ci.yml` has 25.
**What is not measured.** How often an Arabic question now finds its English page: the test set has no such pair. What longer searches and further sources do to an answer: that takes a judged run. The cost holds were not measured again (`eval/economics/holds/deferred_remeasurement.json`).
**Ruled out.** (a) A smaller published number of files a message, or uploads one after another: messages would still be refused while files are read. (b) Erasing removed files after thirty days: it reopens keeping them, and an answer may quote one. (c) A lower floor across languages: it lets in passages about something else. (d) Comments in the index: without a label they would be quoted as the document's own words. (e) Searching for papers by the router's words alone: it loses the title a student pasted (23 of 43 found, against 42).
**Migration.** 0105: `users.email_asserted_at`, nullable. 0106: `ix_message_citations_chunk_id` and `ix_document_citations_chunk_id`.
**Governs.** §4.6, §5.2, §6.3, §7.6, §10.1.1, §10.5, §10.7.3, §16.1, §18.5, §18.11, §29.3, `eulen/accounts/dependencies.py`, `eulen/accounts/storage.py`, `eulen/accounts/ledger.py`, `eulen/knowledge/library.py`, `eulen/knowledge/external/query.py`, `eulen/knowledge/ingestion/structural.py`, `eulen/workspace/jobs.py`, `.github/workflows/live-provider.yml`.

### 32.149 Consent is recorded, and an account waits for it
**Decision** (founders, 2026-12-25, with the Privacy Policy and the Terms; `eulen-frontend`, `53-site-privacy-and-security.md` D1). Sign-up asks for consent and the backend records it. The mechanisms are engineering's.
**A step after sign-up, not a field in it.** The identity provider hosts every way in, and two of the three never pass a form of Eulen's. The first authenticated request is the one moment they share, and accounts that already exist can only be asked there too.
**Changes wait, reading does not.** An existing student must not find their work gone behind a form, and somebody who refuses new terms has to be able to take their work, cancel and leave.
**Each statement has its own column.** A single "accepted" would have to be explained by the text of its time.
**The account's own standing work waits too** (2026-12-26). This record first let a scheduled task go on while its owner had not answered. The Privacy Policy rests that processing on the consent, so it stops: what repeats is skipped, what is finite is held, and both go on by themselves after the acceptance. A person who has not agreed can also stop a task for good. A Deep Research run or a Council session already asked for is finished: it was asked for under the texts its owner had accepted, minutes before the version changed.
**Accepted consequence.** The day a version comes into force, reminders, recaps and tasks stop for everyone until each person next opens the app and accepts. The frontend has to ship the step before this is deployed, or every account is refused with nothing to press.
**Ruled out.** (a) A flag in the identity provider's sign-up data: a person's browser writes it, and a social sign-in has none. (b) Refusing every route: nobody could read what they are leaving. (c) Withdrawing consent by itself: the Privacy Policy makes it the same as closing the account (6.3).
**Migration.** 0107: `consents`.
**Governs.** §4.2, §5.3, §5.7, §6.5, §25.4, §26.2, `eulen/accounts/consent.py`, `dependencies.py`, `router.py`.

---

*End of document.*
