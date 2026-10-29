# Eulen modular monolith — Phase 0: map, boundaries, block manifest, contracts, baseline

**Status:** Phase 0 complete on `main` (2026-10-28). It is the foundation Phase 1's parallel work stands on: what the system is today, where its boundaries are, how a block declares itself, which contracts hold it, which known violations are baselined, and what must be frozen before parallel work starts.

**What it does not change.** No behaviour. The API mounts the same 140 routes from the same 19 routers in the same order, and its OpenAPI document is byte-identical (§5.5). The worker registers the same 34 jobs and the scheduler seeds the same 10 schedules. Nothing moved between packages. The one source refactor (B1, §4.3) replaced an import with the resolver its neighbours were already injected with.

**Relationship to the architecture.** `EULEN_BACKEND_ARCHITECTURE.md` §2.1 and §32.1 already decide the shape: a modular monolith whose eleven functional areas are packages "with explicit internal interfaces", not services. This document does not reopen that. It makes the interfaces explicit, measures how far the code is from them, and holds them by tool rather than by intention. Phase 1 adds one package beside the eleven — the platform-services tier (§3.4, D1(b)) — which is not a functional area and does not reopen the eleven.

---

## 1. Scope, rules and how to read this

- **Phase 0** (this document): map, boundaries, the manifest and registry, the contracts and their baseline, the green baseline. Owned by one agent, on `main`, in small reversible commits.
- **Phase 1**: parallel agents, one work package each (§8.2). They resolve baseline entries and narrow each block's public surface to its target interface.
- **Rules carried into Phase 1**: no behaviour change without a stated reason; no blind deletion; a baseline entry is removed by the change that resolves it and never added; fast, bounded tests run locally, heavy suites only in CI.
- **Section numbers are stable.** Code cites them: `pyproject.toml`'s `[tool.importlinter]` cites §3.3, §4 and §4.3, and the manifest modules cite §5.

---

## 2. The map

### 2.1 Process roles

One codebase, three always-on roles and one run-and-release image (`Procfile`, §32.1):

| Role (`Procfile` entry) | Entry point | What it builds | Reads from the registry |
|---|---|---|---|
| `api` | `eulen/main.py` → `create_app` | every runtime; mounts every route | routes (§5.2), startup check |
| `scheduler` | `eulen/scheduler.py` | the due-work dispatcher | seeders, startup check |
| `worker-scheduled`, `worker-interactive`, `worker-post-turn`, `worker-long-running` (+ the `long_running_agent` pool) | `eulen/worker.py <queue>` | every runtime, in `on_startup` | startup check; its static `QUEUE_FUNCTIONS` is held to the manifests' jobs (§5.4) |
| `ingest` | `python -m eulen.knowledge.ingest` | the book-library batch pipeline | — (a batch tool inside the knowledge block) |

**Each process builds the whole system.** Every runtime is constructed in the `api` lifespan and in the worker's `on_startup`, whatever that process serves. Importing the entry point costs 4.5–4.8 s and 211–217 MiB in every role: `eulen.scheduler` loads 254 `eulen` modules and `eulen.main` loads 279. That is why the registry can be imported by all three roles for about 25 modules and 6 MiB (measured during Phase 0). Per-block startup hooks that build only what a role serves are Phase 1 work (§8.2, WP-R).

**Dependency groups by image.** `api`, `worker-long-running` and `ingest` sync the `ingest` group (Docling, OCR SDK, PDF libraries); the other roles sync the runtime set only. Availability of the document routes is an import probe in the process that answers it (§32.44, `eulen/knowledge/ingestion/registry.py`).

### 2.2 Import graph

Measured with `grimp` over `eulen/` and `config/`: 297 modules and 1,637 import edges. Of those edges, 725 cross between packages and 823 cross a package boundary once the process roles are counted. The matrix below counts module-to-module edges between packages (row imports column). The process roles are excluded, since composing every package is their job.

| from \ to | agt | wsp | ret | bil | ana | cht | mem | knw | inf | acc | sec | dat | obs |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **agent** | · | 6 | 8 | 1 | 3 | 21 |  | 24 | 38 | 45 |  | 12 |  |
| **workspace** | 1 | · | 1 |  |  | 6 |  | 36 | 12 | 58 | 5 | 25 |  |
| **retention** | 2 |  | · |  |  | 6 |  | 1 | 5 | 16 |  | 5 |  |
| **billing** |  |  | 2 | · | 1 |  |  |  |  | 25 | 3 | 6 |  |
| **analytics** | 1 | 1 | 3 | 1 | · | 3 | 1 | 2 | 2 | 13 | 2 | 11 | 1 |
| **chat** | 2 | 5 |  |  |  | · | 6 | 28 | 20 | 36 |  | 17 |  |
| **memory** |  |  |  |  | 1 | 3 | · | 2 |  | 8 |  | 1 |  |
| **knowledge** |  | 1 |  |  | 12 | 2 | 5 | · | 20 | 47 | 2 | 33 | 3 |
| **inference** |  |  |  |  |  |  |  |  | · | 17 |  | 4 | 1 |
| **accounts** |  |  |  |  | 8 |  |  |  | 1 | · | 6 | 13 |  |
| **security** |  |  |  |  |  |  |  |  |  |  | · | 5 |  |
| **data** |  |  |  |  |  |  |  |  |  |  |  | · | 1 |
| **observability** |  |  |  |  |  |  |  |  |  |  |  |  | · |

Columns are ordered by the target layering (§3). Everything below the diagonal is a downward import. The 71 entries the layers baseline started with (§4.3) named the upward imports and the imports between siblings in the top tier; 26 remain.

**Package-level cycles today:** chat ↔ agent, chat ↔ workspace, chat ↔ memory, chat ↔ knowledge, memory ↔ knowledge, agent ↔ workspace, agent ↔ retention, and accounts ↔ analytics, which is the kernel depending on a block. All but the last trace back to a handful of misplaced modules, not to tangled domains (§4.3).

### 2.3 Coupling

- **The kernel's hubs.** `eulen.data.engine` is imported from 57 modules outside `data`, and `eulen.data.redis` from 27. Within `accounts`, `subscriptions` and `ledger` are each imported from 35 outside modules, `models` from 34, `credits` from 31, `errors` from 28 and `metering` from 21. `eulen.inference.client` is imported from 20 and `wire` from 17. These counts include the process roles. This is the kernel working as intended: every block meters, authenticates and stores through it.
- **The surprise hub.** `eulen.analytics.vendors` is imported from 16 modules across accounts, knowledge and agent. It is the price catalogue's unit vocabulary living in a feature block (B2).
- **De facto public surfaces.** 112 modules are imported by some other package. By package: knowledge 32 (of 94 modules), accounts 20 (of 32), inference 12 (of 13), chat 10 (of 16), security 7, data 6, analytics 6, workspace 6 (of 44), memory 3, observability 3, retention 3, agent 2 (of 20), billing 2. Phase 0 freezes these exact sets (§4.1): Phase 1 can shrink them, never silently grow them.

### 2.4 Shared state

Process-level, in-memory:

| State | Where | Written by | Note |
|---|---|---|---|
| Settings singleton | `config.get_settings` (`lru_cache`) | first caller | frozen object; roles copy it with their `service_role` |
| Health registry | `eulen.observability.health.registry` | `data.register_dependencies`, `inference.runtime.register_inference_dependency` | emptied between tests by `tests/conftest.py` |
| Analytics sinks | `analytics.streams.register_streams` (module global) | `main` lifespan, worker `on_startup` | reached from requests, jobs and sweeps alike |
| Account-departure hook | `accounts.service.register_departure` (module global) | `main` lifespan | lets `accounts` call study groups and reference managers without importing them |
| Per-process runtimes | `app.state.<name>` (API), the worker's `ctx` keys | lifespan, `on_startup` | the worker enumerates its keys in `APPLICATION_CONTEXT_KEYS` |
| Function caches | `lru_cache` in `inference.tokens`, `agent.scheduling`, `knowledge.external.sanitize`; `ocr.register_heif` | first call | pure caches |

Durable, shared by every process: Postgres (§2.5), Redis under one key namespace (`eulen.data.redis.KeyRole`: queues, buckets, admission, streams, cache), object storage under `StoragePrefix`, and `due_work`. That is the one table infrastructure owns: every block's recurring work is a row there, claimed by the scheduler.

The two module-global hooks (`register_streams`, `register_departure`) are inversion points: a lower package exposes a slot and the composition root fills it. They are the pattern B3 and B4 should follow (§4.3), not debt.

### 2.5 Database table ownership

74 mapped tables, every one owned by exactly one package (each defined in that package's `models` modules), plus `due_work` in `data`:

| Owner | Tables |
|---|---|
| accounts (15) | `users`, `user_identities`, `subscriptions`, `entitlement_snapshots`, `credit_buckets`, `credit_ledger`, `ledger_lines`, `balance_movements`, `overage_balances`, `web_search_quota`, `institutions`, `institution_seats`, `institution_events`, `universities`, `majors` |
| knowledge (13) | `corpus_documents`, `corpus_document_pages`, `corpus_document_references`, `corpus_chunks`, `corpus_chunk_embeddings`, `corpus_page_images`, `corpus_page_embeddings`, `corpus_lexeme_frequencies`, `corpus_lexeme_totals`, `ocr_page_results`, `source_records`, `retrieval_events`, `web_cache` |
| agent (12) | `deep_research_runs`, `council_sessions`, `council_takes`, `scheduled_tasks`, `task_runs`, `skills`, `skill_publications`, `study_groups`, `study_group_members`, `study_group_invites`, `study_group_events`, `study_group_reports` |
| workspace (12) | `library_items`, `documents`, `document_revisions`, `document_citations`, `document_edit_requests`, `card_sets`, `cards`, `card_set_attempts`, `card_attempts`, `exports`, `reference_manager_connections`, `reference_import_records` |
| chat (7) | `threads`, `messages`, `generations`, `turn_requests`, `attachments`, `message_attachments`, `message_citations` |
| billing (4) | `stripe_events`, `overage_purchases`, `seat_fallback_charges`, `seat_fallback_consents` |
| retention (4) | `notifications`, `notification_preferences`, `daily_activity`, `recaps` |
| analytics (3) | `outbound_events`, `memory_event_outbox`, `account_exports` |
| security (2) | `device_signals`, `disposable_domains` |
| memory (1) | `user_memories` |
| data (1) | `due_work` |

**Cross-block foreign keys.** Every block references `users` (and memory and knowledge reference `universities` and `majors`), which is expected of the kernel. Between blocks:

- agent → chat: `deep_research_runs.thread_id`, `study_group_events.thread_id`, `study_group_reports.message_id`.
- chat → knowledge: `message_citations.chunk_id`.
- knowledge → chat: `retrieval_events.generation_id`. Together with the previous entry this is the one foreign-key cycle between blocks. The telemetry row belongs with the generation it describes, or keeps a plain id.
- workspace → knowledge: `document_citations.chunk_id`, `library_items.bookmarked_document_id`.
- billing → accounts: `seat_fallback_charges.seat_id`.

**Cross-block ORM reads**, where one block queries another's tables directly: workspace reads accounts, knowledge and chat models; agent reads chat, retention and workspace; retention reads chat and agent; memory reads chat; knowledge reads memory and workspace; analytics reads every block for the account export. Each one is an import in the baseline (§4.3), so the contracts already list them. Moving the migrations into blocks is **not** proposed: one Alembic history across blocks is simpler, and the parallel-revision hazard is handled by a freeze rule (§8.1, F5).

---

## 3. Boundaries

Four kinds of code, and the difference is what may change and who may plug in.

### 3.1 The kernel — fixed, never pluggable

| Package | Owns | Public surface today |
|---|---|---|
| `inference` | context assembly (`context`, `prompt`, `wire`), the one metered provider path (`metered`, `client`, `admission`), reasoning, structured output, token estimation | 12 modules |
| `accounts` | identity and the authorization boundary (`identity`, `dependencies`, `errors`), metering and the credit engine (`credits`, `buckets`, `ledger`, `metering`, `movements`, `fuse`, `pricing`), entitlement and subscriptions | 20 modules |
| `security` | transport hardening, abuse and rate limiting, the secret box, signed requests, Turnstile | 7 modules |
| `data` | Postgres, Redis, object storage, `due_work` | 6 modules |
| `observability` | logging, redaction, Sentry, health | 3 modules |
| `config` | settings only (sibling of `eulen/`) | — |

**Never pluggable** is a property the code already has, and Phase 0 makes it explicit. Nothing reaches the provider except through `MeteredInference` (§0.3). The kernel manifest cannot be disabled (`FixedEnablementError`), and neither can the platform tier's (§3.4): a deployment that switched the tier off would start with the blocks' ports unfilled. Kernel packages may import no block (the `layers` contract). `IdentityProvider` (`eulen/accounts/identity.py`) is a port for vendor *portability* (§32.4), with one implementation chosen by decision. It is not an extension point, and nothing selects between identity providers at runtime.

**Two kernel-adjacent services live inside feature blocks today** and are the largest structural debt. The price catalogue's units (`analytics.vendors`, B2) and the event port (`analytics.outbox`, `streams`, `tinybird`, `activity`, B3) are imported by the kernel itself. They belong beneath every block, so they move into the kernel.

### 3.2 The feature blocks

Each block is one package and declares itself in its own `manifest.py` (§5). The table gives each block's de facto interface, frozen by its `protected` contract, and the narrower target its Phase 1 owner works toward.

| Block | Owns (§ of the architecture) | Frozen public surface | Target interface |
|---|---|---|---|
| `chat` | threads, turns, attachments, streaming, post-turn jobs (§7, §8.6, §11.3) | `attachments`, `conductor`, `ingestion`, `models`, `router`, `runtime`, `schemas`, `service`, `streaming`, `turn` | `service` (thread and turn operations), `streaming` (reattachment), read-only `models` for the account export; `router` and `turn` private |
| `knowledge` | retrieval, sources, citations, corpus, ingestion pipeline (§10) | 32 modules | `retrieval` and `sources` (the `Source` port), `corpus` and `passages` (grounding), `citations`, `ingestion.registry` and `ingestion.pipeline`, `runtime` |
| `memory` | the memory panel and lifecycle (§11) | `lifecycle`, `models`, `service` | `service`; `lifecycle` private once B7 inverts it |
| `agent` | Deep Research, Council, tasks, skills, study groups (§12–§16.5) | `models`, `skills` | a query interface over runs for the dashboard and exports (B6), and the skill catalogue read moved below `chat` |
| `workspace` | Library, Writer, cards, diagrams, exports, reference managers (§16) | `card_generation`, `cards`, `diagrams`, `models`, `pagination`, `reference_export` | card-set and Library operations as service functions; `diagrams` leaves as an extension point (B5) |
| `retention` | Dashboard, streak, recap (§17) | — (B4 moved delivery, its rows and the task-label rule beneath the blocks) | — |
| `billing` | Stripe, overage, institutional seats (§19) | `admin`, `models` | none to other blocks, once B9 moves the signed-request model |
| `analytics` | Track A feed, reconciliation, metrics, account export (§23, §25) | 6 modules | none, once B2 and B3 move the kernel halves out |

### 3.3 Extension points

Places where implementations plug in behind a protocol the owning package defines. Implementations at one point are interchangeable, and the `independence` contracts hold that for five of them.

| Point | Protocol (owner) | Implementations | Enabled by | Contract |
|---|---|---|---|---|
| Model-visible tools | `ToolDefinition` / `ToolRegistry` (`eulen/inference/tools.py`, kernel) | the research search (`agent.research_tools`) | always on | declared in the agent manifest's `tools` |
| Retrieval sources | `Source` (`eulen/knowledge/sources.py`) | book library and personal material (`knowledge.library`), `external.academic`, `external.papers`, `external.websearch` | per source, in `knowledge.runtime` | `retrieval-sources` (kept) |
| Academic providers | `AcademicProvider` (`eulen/knowledge/external/providers/__init__.py`) | arXiv, CORE, Crossref, DataCite, DOAJ, OpenAlex, PubMed, Semantic Scholar, Springer | keys, `disabled_retrieval_providers` | `academic-providers` (kept) |
| Web search | `WebSearch` (`eulen/knowledge/external/websearch.py`) | Brave, Tavily | `web_search_provider` and key | inside one module today |
| Fetch rungs | `FetchLadder` (`eulen/knowledge/external/fetch.py`) | `curl_cffi`, Firecrawl, hosted browser | key or URL, **and** a catalogued price | — |
| Reranker | `Reranker` (`eulen/knowledge/rerank.py`) | hosted route, in-process `rerankers` | `retrieval_reranker_*` | — |
| Document parsers, OCR engines | `DocumentParser`, `OcrEngine` (`eulen/knowledge/ingestion/parsers.py`) | Docling structural, plain/source, Azure OCR, local OCR, Grobid, transcription | accepted-type registry, import probe (§32.44) | `document-engines` (B11) |
| Visual embedder | `VisualEmbedder` (`eulen/inference/visual_embedding.py`) | the hosted route | `visual_embedding_model` | — |
| Export renderers | — (one module per format) | DOCX, PDF, PPTX, XLSX | always on | `export-renderers` (B12) |
| Reference managers | — (one module per vendor) | Zotero, Mendeley | client id and secret, encryption key | `reference-managers` (kept) |
| Mail | `Mailer` (`eulen/services/mail.py`) | the email API | `email_api_key` | — |
| Diagram rendering | — (`eulen/workspace/diagrams.py`) | the diagram browser | `diagram_render_browser_url` | B5 makes it one, reached through a port (D1) |

**Config enablement and availability today.** Every "Enabled by" cell above is a configuration fact. Whether that capability is *available* is decided separately, inside each runtime builder. For example, the browser rung is reachable only when its vendor is priced, a document route only when its engine imports, and a reference manager only when an encryption key exists. That is the rule this phase generalises in §5.3. The extensions stay where they are in Phase 0. Lifting them onto the manifest's mechanism is work package WP-E (§8.2), which is where the open decision D5 bites.

### 3.4 The platform-services tier

A twelfth package, `eulen/services/`, holds the code two or more blocks need and no block owns (D1, decided by the founder on 2026-10-29 as option (b)). It sits in the `layers` contract between the blocks and the manifest type: beneath every block, so each of them reaches it downward, and above `eulen/blocks.py`, whose `BlockManifest` its own manifest declares itself with.

**The admission rule, and it is the whole rule.** A service enters only if **two or more blocks need it** and **it needs nothing from any block**. Both halves are held by tool rather than by intention. The `layers` contract refuses an import from the tier into any block, because the tier is beneath all of them. `tests/eulen/test_services.py` reads the `services-surface` contract's `ignore_imports` and fails unless every module on that frozen surface has at least two block importers — import-linter can forbid an edge but cannot count callers, so the first half is held against the source tree. Anything else entering the tier needs the founder's approval.

- **Admitted now:** what B4 moved — §17.4's notification delivery, the notification row and its preferences, the two product-fact rows, the one `Retry-After` parser and the one task-label rule, needed by `agent`, `analytics`, `billing`, `knowledge`, `workspace` and `retention` — and §16.4.1's diagram renderer (B5), needed by `chat` and `agent`.
- **Refused by the rule, and this is the rule working:** card sets and Library reads need `workspace`'s models, so they stay in `workspace` behind D3's injected port; `workspace.reference_export` reads `knowledge.models`. Neither may enter.

**What it is built from.** The kernel — `inference`, `accounts`, `security`, `data`, `observability` — and `eulen/blocks.py`, and nothing else. It is not an extension point (§3.3): an extension point is where interchangeable implementations plug in behind a protocol, and a platform service is one implementation several blocks call. The diagram renderer is both at once — B5's port is its extension point, and the renderer behind the port is what moves here.

**What does not move.** `retention` keeps the Dashboard, the streak and the recap; only what delivery needs moves out. The move changes no table and adds no Alembic revision: the models move and the tables keep their names and rows.

---

## 4. Contracts

### 4.1 What is enforced

`[tool.importlinter]` in `pyproject.toml` holds 21 contracts, run as `lint-imports` in CI's lint job and in pre-commit:

1. **`config`** (forbidden): `config/` imports nothing from `eulen/`.
2. **`layers`** (layers, exhaustive over `eulen/`). From the top:
   - `main | scheduler`
   - `worker`
   - `registry`
   - `agent | workspace | retention | billing | analytics`, independent of one another
   - `chat`
   - `memory`
   - `knowledge`
   - `services` (§3.4)
   - `blocks`
   - `inference`
   - `accounts`
   - `security`
   - `data`
   - `observability`

   "Exhaustive" means a new top-level package or module fails until it is placed.
3. **Fourteen surface contracts** (protected), one per package. Another package may import only that package's frozen public modules (§3.2). The process roles and the registry are allowed to import everything.
4. **Five extension-point contracts** (independence): academic providers, retrieval sources, reference-manager vendors, document engines, export renderers.

`TYPE_CHECKING` imports count. `tests/eulen/test_package_layout.py` still holds the two cross-cutting packages by reading each file's own import statements. The `layers` contract now holds the same rule more strictly, indirect imports included, and whether to retire the older check is D8.

Both directions were checked when the contracts were written: all 20 hold on `main`, and removing one baseline entry or one public module breaks the contract it belongs to. Phase 1 added the fourteenth surface (`services`, WP-P), so `lint-imports` now runs 21.

### 4.2 Changing them in Phase 1

- **Resolving a violation:** remove its `ignore_imports` line in the same change. A stale line fails the run (`unmatched_ignore_imports_alerting = error`), so forgetting is impossible.
- **Adding a violation:** never. A change that needs a new upward import is a design question for the block's owner and the kernel's, not a baseline entry.
- **Growing a surface:** an edit to that package's `ignore_imports`, in the pull request that needs it, with the reason in the description.
- **A new module or package:** give it a layer. The contract is exhaustive, so it fails until you do.

### 4.3 The violation catalogue

80 direct imports at the start of Phase 0. Six were resolved in Phase 0 itself, which leaves 71 in `layers` and three in the extension-point contracts. Phase 1 has since resolved B2, B3, B4, B6, B10 and B11/B12, leaving **26** in `layers`; the extension-point contracts are now empty, because B11's hoist removed their last three. Each family is named by what has to move or be put behind a port. Counts are direct import edges.

| ID | What | Edges | Fix | Work package |
|---|---|---|---|---|
| B1 | Six routers imported `eulen.worker` for `queue_for` | 6 → **0** | **Resolved in Phase 0**: they read `queue_of` from their runtime, as `ChatRuntime` already did | — |
| B2 | `analytics.vendors` (`Vendor`, `VendorUnit`) is the price catalogue's unit vocabulary, imported by accounts (4), knowledge (9) and agent (3) | 16 → **0** | **Resolved in Phase 1**: the vocabulary lives in `accounts.pricing.vendors`, beneath every importer, and the manifest's `vendors` field is `frozenset[Vendor]` | — |
| B3 | The transactional outbox and stream sinks (`outbox`, `memory_outbox`, `streams`, `tinybird`, `activity`), imported by accounts, knowledge, memory and billing | 9 → **0** | **Resolved in Phase 1**: they live in `accounts.events` — the only layer position above `accounts.pricing` and below every importer; analytics keeps delivery, reconciliation and the export | — |
| B4 | Notification delivery and its row (`retention.notifications`, `models`), the `Retry-After` parser and the task-label rule, used by agent (8), analytics (3), billing (2) and workspace (1) | 14 → **0** | **Resolved in Phase 1**: they live in `eulen.services` (§3.4), which imports the kernel and nothing else; `retention` keeps the Dashboard, streak and recap, and its public surface to other blocks is empty; the models move and the tables do not | — |
| B5 | Diagram rendering and helpers in `workspace` (`diagrams`, `pagination`, `reference_export`), used by chat (5) and agent (3); agent tasks building card sets and the corpus sweep reading Library rows (5) | 13 | **D1(b), D3(a)**: the renderer moves into the tier and becomes an extension point `chat` and `agent` reach through a port; card sets and Library reads stay in `workspace` behind D3's injected port. `pagination` (workspace + agent) may enter the tier; `reference_export` cannot, because it reads `knowledge.models` | WP-B5 |
| B6 | `agent.models` and `agent.skills` read by chat, retention, workspace and analytics | 6 → **1** | **Resolved in Phase 1, bar the export read**: `chat.agent_reads` declares the `AgentReads` port and `agent.queries.AgentQueries` fills it from the composition root, so five of the six edges are gone and the skill catalogue read moved beneath `chat`; `analytics.account_export` still reads `agent.models` until B9's export port | — |
| B7 | memory and knowledge reach up into chat (memory reads a turn's messages, the memory router uses chat's runtime, the attachment job and corpus sweep act on chat rows) | 5 | `chat` passes data down, or the job moves to the row's owner | WP-B7 |
| B8 | knowledge reaches up into memory (the re-embed sweep; the offline memory harness under `knowledge.evaluation`) | 5 | the re-embed sweep's memory half moves to `memory`; where the harness lives is D4 | WP-B7 |
| B9 | `agent.router` uses billing's signed-request model; the account export reads billing rows | 2 | signed administrative requests to `security.signed_requests`; the export reads through billing | WP-B9 |
| B10 | `accounts.pricing.holds` lazily imports `inference.reasoning` for the wire effort values | 1 → **0** | **Resolved in Phase 1**: the effort vocabulary lives in `accounts.reasoning`, beside the stored temperature it derives from, and `inference.reasoning` re-exports the five names | — |
| B11 | `ocr.py` holds the local engine *and* the shared page rendering and box conversion; Azure OCR and the decoders reach it | 2 → **0** | **Resolved in Phase 1**: the shared half lives in `knowledge.ingestion.render`, beside the `OcrEngine` protocol and byte-identical by AST to what it replaced; `ocr.py` keeps the local engine and re-exports it, because `ingestion.ocr` is the module the knowledge surface publishes | — |
| B12 | The PPTX renderer takes two units from the DOCX renderer | 1 → **0** | **Resolved in Phase 1**: `EMU_PER_CSS_PIXEL` and `MONOSPACE` live in `workspace.export.layout` | — |

---

## 5. The block manifest and registry

### 5.1 What a block declares

`eulen/blocks.py` defines `BlockManifest`. Each feature block's `manifest.py` holds one, named `MANIFEST`. The kernel's lives in `eulen/registry.py`, because the manifest type sits above the kernel it describes. The platform-services tier (§3.4) has one too, in `eulen/services/manifest.py`, with `kind=PLATFORM`: its services are reached by several blocks, so the startup check has to cover them before any block that reaches one serves.

| Field | Meaning | Held by |
|---|---|---|
| `name`, `kind` | the package name; one of three kinds — `KERNEL`, `PLATFORM`, `FEATURE` — and only the last may be switched off | registry test: unique, kernel first and only once, then the tier, then features |
| `routes`, `internal_routes` | the routers the API mounts. Published first in registry order, then machine-only (outside `/v1`, signed requests) | test: every router in the tree is mounted, once, by the block that defines it |
| `jobs` | the ARQ jobs the block's work runs as | worker startup and test: the queue registry is exactly these, once each, each defined in its block |
| `schedules` | the seeders the scheduler runs at boot | test: every `ensure_*_schedules` in the tree is listed, once, by its block |
| `settings` | the `AppSettings` fields the block owns. Unclaimed fields are the kernel's | test: each claimed field exists, is claimed once, is read by its block or the process roles, and by no other package except the log redactor |
| `tools` | model-visible tool declarations | test: unique names |
| `prompts` | modules that declare the text they put in front of the model (a `## Model Experience` block) | test: exactly the modules carrying a block, which covers `[tool.eulen.model_experience].paths` and seven more (D9), each inside its block |
| `actions` | metered actions charged for the block's work, each held at its bound by the kernel | test: every `Action` belongs to exactly one block |
| `vendors` | vendor billing units the block incurs | test: each is a catalogued `Vendor` value |
| `requires` | modules the block imports lazily and cannot run without | the startup check (§5.3) |
| `enabled` | a predicate over the settings | the startup check; a fixed kind (`KERNEL`, `PLATFORM`) cannot have one |

Today's settings claims: knowledge 52, agent 29, workspace 14, billing 14, analytics 10, chat 8, retention 2, memory 0. That is 129 of `AppSettings`' 213 fields. The other 84 are the kernel's: identity, abuse, the inference provider, embeddings, text search, worker topology, and the fields several blocks share.

### 5.2 The registry

`eulen/registry.py` imports every manifest by name and lists them in mount order:

> kernel, services, chat, memory, billing, agent, workspace, retention, analytics, knowledge

Explicit imports, not discovery, so `mypy`, `lint-imports` and the dead-code gate (`tools/unused_code.py`) all see every block. A block not imported there exists in no process. Every process role reads the registry:

- **`api`** mounts `mounted_routes(...)`.
- **`scheduler`** runs `seeders(...)`.
- **The worker** holds `QUEUE_FUNCTIONS` to the manifests' jobs.

Which queue class runs a job remains the worker's decision (§24.2, process topology). Moving it into the manifest is WP-J.

### 5.3 The startup check — enablement never implies availability

`require_available(MANIFESTS, settings)` runs in every role before anything is served: before routes are mounted, before seeding, before a worker starts. It works through three states:

- **Disabled.** If a block's `enabled` predicate is false, the block is disabled: its routes are not mounted and its schedules are not seeded.
- **Unavailable.** If an enabled block's `requires` modules cannot be located (`find_spec`, the probe §32.44 already uses), it is unavailable. The process **refuses to start**, naming every such block and module (`UnavailableBlocksError`). This is the "a missing dependency is a boot failure" posture `config/production.py` takes for secrets, applied to what is installed.
- **Available.** Everything else.

Each role logs one `Blocks assessed` line listing what is enabled and what is disabled.

Today every block is enabled and none lists a lazily imported requirement. Each block's hard dependencies are module-level imports, which fail before any check could run, and its optional ones belong to extensions that degrade per §32.44. So the check passes in every profile, and a test proves it does. Its job is to be the one mechanism a block made optional, or an extension lifted onto the manifest (WP-E), inherits instead of inventing its own.

### 5.4 The worker's registry check

The worker's queue registry is static, so a disabled block's job would still be registered. `require_registered` refuses that, as well as any job registered but declared by no block, and any job declared but registered on no queue. It turns a forgotten registration into a named boot failure rather than work that silently never runs.

### 5.5 What Phase 0 proved about the wiring

- The API's flattened route table was dumped before and after mounting moved to the registry: path, methods, name, endpoint and `include_in_schema` for all 140 routes and 19 routers. The two dumps are identical, and `openapi.json` is byte-identical.
- 34 jobs are registered and 34 declared, a one-to-one partition. All 10 seeders are present.
- `python -m eulen.worker` imports the registry without loading a second copy of `eulen.worker`. That double load is the hazard B1's resolution removed: a router importing the worker that runs as `__main__`.
- `tests/eulen/test_blocks.py` was mutation-checked. Claiming a kernel-read setting, claiming a field another block reads, dropping a router, dropping a seeder, leaving an action unowned, and dropping a listed or an unlisted prompt module each fail their test.
- The Model Experience list was deliberately left unchanged. Adding the seven unlisted declaring modules would change the hold record's fingerprint. That was tried in Phase 0, failed the record's own test, and was withdrawn (D9).

---

## 6. Green baseline

Recorded before any structural change, on `44f643f9`, the head of `main` when Phase 0 began:

| Gate | Result | Where |
|---|---|---|
| Lockfile | `uv lock --check` clean | local |
| Lint | `ruff check` clean; `ruff format --check` 932 files clean | local, and CI run 40625521259 |
| Types | `mypy --strict`: no issues in 933 files | local, and CI run 40625521259 |
| Repository rules | Model Experience, agent instruction files, licences, dead-code gate: all pass | local, and CI run 40625521259 |
| Tests | **10,783 passed, 0 failed**: the full push gate, no test selection (`SELECTED_TESTS` empty), 19 min 14 s | CI run 40625521259, Test job 122948780027 |
| Coverage | **95.07%** (58,653 statements, branch coverage) against the 95.00% floor | same job |
| Retrieval Tier 1 | passed | same job |

After Phase 0's commits, locally: ruff clean, `mypy --strict` clean on 944 files, `lint-imports` 20 of 20 kept, and the dead-code gate, Model Experience, agent-instruction and licence rules all pass. 374 tests pass across the composition roots, the registry, the authorization route walk, documentation references and the hold-record checks; 179 skip without local Postgres or Redis, and CI runs those. No full-suite CI run was made for Phase 0 (§8.1, F1).

---

## 7. Decisions

These were open while Phase 0 was written. The founder decided all nine on 2026-10-29, quoting the conditions that bind each; the rows keep the Phase 0 options and recommendation so the reasoning that was weighed stays legible, and the decision governs wherever it differs from the recommendation. `[DECIDED]` items are revisited only on proven benefit, by founder decision.

| ID | Decision | Options | Recommendation → decision |
|---|---|---|---|
| D1 | Where shared services live: notification delivery (B4) and diagram rendering (B5) | (a) into the kernel; (b) a new platform-services tier between the kernel and the blocks, which is a twelfth package; (c) each stays in its block behind an injected port, like `register_departure` | (c) for both, so §1's eleven areas stay eleven. Each service gets a port that the composition root fills and `chat` and `agent` call. (b) only if more shared services turn up during Phase 1. **Decided (b), over the recommendation**: a twelfth tier, `eulen/services` (§3.4), with the admission rule and `PLATFORM` manifest kind. Retention keeps the Dashboard, streak and recap; the models move and the tables do not |
| D2 | Whether `accounts` splits: institutional administration and university/major reference data are features inside a kernel package | (a) keep as kernel; (b) lift institution administration into a block | (a) for Phase 1; revisit after B2 and B3 shrink `accounts`' surface |
| D3 | Agent tasks building card sets, and the corpus sweep reading Library rows (B5) | (a) workspace exposes operations agent calls; (b) the capability moves to agent | (a) |
| D4 | `eulen/knowledge/evaluation/` is an offline harness inside the shipped package (it imports the dev-only `ragas`) | (a) stays; (b) moves under `tools/` | (b), because it is the only reason knowledge reaches memory's lifecycle (B8). `pyproject.toml` records an earlier choice not to move it, so this reopens that |
| D5 | When an extension is lifted onto the manifest (WP-E) and configuration enables it but it cannot run | (a) refuse to start, as blocks do; (b) start without it, logging its state, as §32.44 degrades today | (b) by default, with (a) for any extension production cannot honestly run without. Hosted OCR already fails closed in `config/production.py` |
| D6 | The account export reads every block's tables | (a) each block contributes its rows through an export port; (b) analytics keeps reading them | (a), which removes four baseline edges and every future one |
| D7 | Model-visible text with no Model Experience declaration: `eulen/agent/tasks.py` (deadline-prep instruction and delimiters), `eulen/workspace/drafting.py` and `eulen/workspace/card_generation.py` (drafting and card prompts). Bake-off and harness prompts (`eulen/knowledge/ingestion/candidates.py`, `eulen/knowledge/evaluation/relevancy.py`) are offline | (a) write the declarations before Phase 1 freezes; (b) assign them to the agent and workspace owners as Phase 1 entry work | (b), as a freeze criterion for those two blocks (F6). A declaration needs each prompt's token and cache effect measured, which the owners are best placed to do |
| D8 | Retire `test_package_layout.py`'s import check for the cross-cutting packages, now that the `layers` contract holds it more strictly | (a) keep both; (b) retire the older one | (a) until Phase 1 ends, since two gates on one rule cost nothing while the layers are moving |
| D9 | Seven modules carry a well-formed Model Experience block but are missing from `[tool.eulen.model_experience].paths`: agent's `council`, `deep_research`, `research_tools`, `skills` and `toolloop`, and chat's `compaction` and `titles`. So the lint does not require their blocks, and the hold record's fingerprint, which is computed over exactly that list, does not cover them — although titling and compaction are part of the turn it measured. Listing them was tried in Phase 0 and withdrawn: it fails `test_the_shipped_record_describes_the_configuration_this_product_declares` until the record is re-measured, which is a paid calibration run (`calibrate=true`). Meanwhile `test_blocks.py` holds every declaring module to keeping its block | (a) list them in the next calibration run; (b) list them with a reconciliation declaration in the hold evidence; (c) leave the fingerprint as it is | (a). A change to the title or compaction prompt should make the record stale, and today it does not |

**Decided 2026-10-29, founder:** D1 **(b)** · D2 **(a)** · D3 **(a)** · D4 **(b)** · D5 **(b)** · D6 **(a)** · D7 **(b)** · D8 **(a)** · D9 **(a)**. The conditions attached to each are in the founder's message of that date and bind the package it gates.

---

## 8. Phase 1

### 8.1 Freeze criteria — what must hold before parallel work starts

- **F1 — Verified on CI.** The Phase 0 commits pass the full CI gate on `main`: the full suite and the coverage floor. They were pushed with `[skip ci]`, so this needs one approved full run (§6).
- **F2 — The contracts are law.** `lint-imports` gates every change. A baseline entry is only ever removed; a surface grows only by a reviewed edit (§4.2).
- **F3 — The kernel is read-only to block agents.** The kernel's public modules (§3.1) keep their signatures. A kernel change, including the kernel halves of B2, B3 and B10, is a serial work package with one owner, merged before any block package that depends on it starts.
- **F4 — The manifest schema is frozen.** `BlockManifest`'s fields and `eulen/registry.py`'s order change only through one owner. A block agent edits its own `manifest.py` and nothing else of the mechanism. **Amended once, 2026-10-29 by the founder, for WP-P:** `BlockKind` gained `PLATFORM = "platform"`, so the tier (§3.4) is neither the kernel nor a feature block. The three values, the fixed/manifest-enablement rule and the registry order are held by `tests/eulen/test_blocks.py`; a fourth kind is another amendment, not a line.
- **F5 — Shared files have one owner each.**
  - `pyproject.toml`: contracts, dependencies, model-experience paths.
  - `config/base.py`: settings.
  - `eulen/registry.py`, `eulen/main.py`, `eulen/worker.py`, `eulen/scheduler.py`.
  - Alembic revisions: parallel branches claiming one revision id fork the history, so revision ids are assigned by the owner.

  A block agent requests changes to these; it does not make them.
- **F6 — Decisions in hand.** D1 and D3 are settled before WP-B4 and WP-B5 start, D4 before WP-B7, and D7 assigned before the agent and workspace packages close.
- **F7 — Behaviour stays fixed.** A work package that touches routing proves the route table and OpenAPI unchanged, the way §5.5 did, unless the change is the point. One that touches jobs or schedules leaves `require_registered` and `test_blocks.py` green.

### 8.2 Work packages

Each package has one owner and a stated set of files. The order is constrained only where packages share files.

| Package | Scope | Depends on | Shares files with |
|---|---|---|---|
| WP-B2 | `Vendor` into `accounts.pricing` | — (kernel, serial) | WP-B3 (`accounts/credits.py`), so run them sequentially |
| WP-B3 | the event port into the kernel | WP-B2 | WP-B2 |
| WP-P | the platform-services tier: the package, its layer and protected contract, its manifest and registry entry, the startup check, and the admission rule with the test that holds it (§3.4, D1(b)) | WP-B3 | `pyproject.toml`, `eulen/blocks.py`, `eulen/registry.py`, both documents, `test_package_layout.py` — kernel and shared files, one owner |
| WP-B10 | the effort vocabulary beneath metering and inference | — (kernel, serial) | — |
| WP-B4 | notification delivery beneath the blocks | D1, WP-B3 | WP-B6 (`agent/tasks.py`) |
| WP-B5 | diagrams as an extension point; workspace operations for card sets and Library reads | D1, D3 | WP-B6 (`agent/router.py`, `agent/tasks.py`) |
| WP-B6 | an agent query interface; the skill catalogue read beneath chat | — | WP-B4, WP-B5 |
| WP-B7 | the chat ↔ memory ↔ knowledge cycle (B7, B8) | D4 | — |
| WP-B9 | signed requests to security; the export through billing | D6 | — |
| WP-B11 | extension helpers (B11, B12) | — | — |
| WP-J | the queue class into the manifest, so the worker derives `QUEUE_FUNCTIONS` (the `JobQueue` enum moves beneath the blocks) | — | `eulen/worker.py`, serial |
| WP-R | per-block startup hooks, so each role builds only what it serves | WP-J | the process roles, serial |
| WP-E | config-gated extensions onto the manifest's availability (§3.3) | D5, WP-B2 | `knowledge/runtime.py` |
| WP-S | each block narrows its frozen surface to its target interface (§3.2) | that block's B-items | that block only |

**What parallelises safely from day one:** WP-B10, WP-B11, WP-B6, WP-B9 (once D6 is decided) and each block's WP-S. **What is serial:** the kernel packages and the tier (WP-B2 → WP-B3 → WP-P → WP-B4), and WP-J then WP-R, which own the process roles. WP-B5 also waits for WP-P, because the renderer it moves has nowhere to go until the tier exists.
