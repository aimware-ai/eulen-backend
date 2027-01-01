# Eulen modular monolith — Phase 0: map, boundaries, block manifest, contracts, baseline

**Status:** Phase 0 complete on `main` (2026-10-28). It is the foundation Phase 1's parallel work stands on: what the system is today, where its boundaries are, how a block declares itself, which contracts hold it, which known violations are baselined, and what must be frozen before parallel work starts.

**Phase 1 status (2026-10-30).** Every family in the violation catalogue is resolved, and the `layers` baseline is empty: 71 ignored imports at the end of Phase 0, **0** now (§4.3). The platform-services tier exists (§3.4). Each block's jobs name their queue, and the worker derives its registry from the manifests (WP-J, §5.2). A worker builds the ingestion runtime only when it serves an ingestion job (WP-R, §2.1). Each block's frozen surface is narrowed to what other packages actually import (WP-S, §3.2). The config-gated extensions are on the manifest (WP-E, §3.3), and a disabled block is absent everywhere (§5.3). **WP-S part 2 (2026-11-02, #94, #95, #96 and WP-S2z):** `chat`, `knowledge` and `memory` are at their target interfaces, 45 → 38 published modules, and each entry names the blocks that consume it, so the claim in §2.3 is now held by tool for those three surfaces (§3.2, §4.1). **Kernel surfaces scoped (2026-11-03):** the five kernel surfaces name their consumers the same way, so that claim is held by tool on every surface but the tier's, which `tests/eulen/test_services.py` holds (§2.3). **D9 (2026-11-04, #102):** every module that declares its model-visible text is in the hold record's fingerprint, re-measured by run 41823358126 (§7). **D8 (2026-11-05):** the contracts see every module but Alembic's environment, the 55 migrations included, so the older import check is removed (§4.1, §7). That closes Phase 1. **Bounds doubled, record deferred (2026-11-05, #106):** the three bounds the dial's positions reach were doubled (§7 D9), which leaves the shipped hold record — run 41823358126, holds 4/6/6 — stale by founder decision: it was measured under the old caps, and two D7 modules changed with the doubling, `workspace/card_generation.py` (a claim lease raised above the longer call bound) and `workspace/drafting.py` (a docstring only). The record stays as measured and visibly stale rather than being re-derived or edited to look current; the paid re-measurement is deferred until the founder authorizes it explicitly. `test_the_shipped_record_describes_the_configuration_this_product_declares` skips under `eval/economics/holds/deferred_remeasurement.json`, and that skip holds only while the file matches the exact state it writes down — the record path and its sha256, the recorded configuration, and the drifted module set — so any further change voids it and the check is owed again. Sections 2 to 6 below describe Phase 0's measurement; where Phase 1 changed a fact, the section says so.

**What it does not change.** No behaviour. The API mounts the same 140 routes from the same 19 routers in the same order, and its OpenAPI document is byte-identical (§5.5). The worker registers the same 34 jobs and the scheduler seeds the same 10 schedules. Nothing moved between packages. The one source refactor (B1, §4.3) replaced an import with the resolver its neighbours were already injected with.

**Relationship to the architecture.** `EULEN_BACKEND_ARCHITECTURE.md` §2.1 and §32.1 already decide the shape: a modular monolith whose eleven functional areas are packages "with explicit internal interfaces", not services. This document does not reopen that. It makes the interfaces explicit, measures how far the code is from them, and holds them by tool rather than by intention. Phase 1 adds one package beside the eleven — the platform-services tier (§3.4, D1(b)) — which is not a functional area and does not reopen the eleven.

**A twelfth area since (founder, 2027-01-02).** `eulen/kit`, the Eulen Kit (`EULEN_BACKEND_ARCHITECTURE.md` §16.7), sits above the feature blocks and beneath the registry: it offers their work to other programs, so it imports `chat`, `agent` and `workspace`, and none of them may import it. It owns `kit_requests`; `kit_keys` is `accounts`'. The counts below are as they were measured.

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
| `worker-scheduled`, `worker-interactive`, `worker-post-turn`, `worker-long-running` (+ the `long_running_agent` pool) | `eulen/worker.py <queue>` | every runtime, in `on_startup`, except that the ingestion runtime is built only where an ingestion job is served (WP-R) | startup check; registers `queue_functions` of the enabled manifests, held by `require_registered` (§5.2, §5.4) |
| `ingest` | `python -m eulen.knowledge.ingest` | the book-library batch pipeline | — (a batch tool inside the knowledge block) |

The `Procfile`'s `console` entry is not a role of this system. It is the staff console (`eulen/console`), a separate service that reads no registry, builds no runtime and reaches the product only over `api`'s signed operator surface (§4.1, contract 5).

**Each process builds the whole system.** Every runtime is constructed in the `api` lifespan and in the worker's `on_startup`, whatever that process serves. Importing the entry point costs 4.5–4.8 s and 211–217 MiB in every role: `eulen.scheduler` loads 254 `eulen` modules and `eulen.main` loads 279. That is why the registry can be imported by all three roles for about 25 modules and 6 MiB (measured during Phase 0). Per-block startup hooks that build only what a role serves are Phase 1 work (§8.2, WP-R).

**WP-R, measured (2026-10-30).** In each worker role, one builder was almost the whole startup cost (no other builder took more than 0.2 s): `build_ingestion_runtime`, whose structural-parser availability probe imports docling, torch and transformers. Only the long-running queue's two ingestion jobs use it. The founder ruled (a): a worker builds the runtime only if it serves one of `eulen.worker.PIPELINE_JOBS`. Readers go through `ChatRuntime.require_ingestion()` and `WorkspaceJobs.require_ingestor()`, which raise a named error where the runtime was not built, never a silent `None`. The §32.44 probe is unchanged wherever the runtime is built. Each role was measured in a fresh process, TEST profile, imports excluded:

| Role | Before | After |
|---|---|---|
| `interactive`, `post_turn`, `scheduled` | 9.3 s, RSS +280 MiB | 0.05 s, RSS +1 MiB |
| `long_running` | 9.2 s, RSS +280 MiB | unchanged: it runs the pipeline |

Since 2026-12-24 (§32.147) asking whether Docling is installed no longer imports it. Where the runtime is built, in the long-running role and in `api`, building it takes a second and about 100 MB on a developer's machine, where it took four and about 300.

The founder's ruling put no startup-hook field on the manifest. Each role builds what it serves in its composition root, which keeps port wiring there (D3(a), §8.1 F4).

**Dependency groups by image.** `api`, `worker-long-running` and `ingest` sync the `ingest` group (Docling, `pdfplumber`, OCR SDK); the other roles sync the runtime set only. Availability of the document routes is an import probe in the process that answers it (§32.44, `eulen/knowledge/ingestion/registry.py`).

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

Columns are ordered by the target layering (§3). Everything below the diagonal is a downward import. The 71 entries the layers baseline started with (§4.3) named the upward imports and the imports between siblings in the top tier; none remain. The matrix is Phase 0's measurement and is kept as the record of where Phase 1 started.

**Package-level cycles at Phase 0:** chat ↔ agent, chat ↔ workspace, chat ↔ memory, chat ↔ knowledge, memory ↔ knowledge, agent ↔ workspace, agent ↔ retention, and accounts ↔ analytics, which is the kernel depending on a block. All but the last traced back to a handful of misplaced modules, not to tangled domains (§4.3). **None remain.** The `layers` contract is exhaustive and its ignore list is empty, so every import between packages runs downward or stays inside one tier's package. Because the top tier's blocks are independent of one another, no cycle can form.

### 2.3 Coupling

- **The kernel's hubs.** `eulen.data.engine` is imported from 57 modules outside `data`, and `eulen.data.redis` from 27. Within `accounts`, `subscriptions` and `ledger` are each imported from 35 outside modules, `models` from 34, `credits` from 31, `errors` from 28 and `metering` from 21. `eulen.inference.client` is imported from 20 and `wire` from 17. These counts include the process roles. This is the kernel working as intended: every block meters, authenticates and stores through it.
- **The surprise hub.** `eulen.analytics.vendors` is imported from 16 modules across accounts, knowledge and agent. It is the price catalogue's unit vocabulary living in a feature block (B2). Resolved in Phase 1: the vocabulary is `accounts.pricing.vendors`, beneath every importer.
- **De facto public surfaces.** 112 modules are imported by some other package. By package: knowledge 32 (of 94 modules), accounts 20 (of 32), inference 12 (of 13), chat 10 (of 16), security 7, data 6, analytics 6, workspace 6 (of 44), memory 3, observability 3, retention 3, agent 2 (of 20), billing 2. Phase 0 freezes these exact sets (§4.1): Phase 1 can shrink them, never silently grow them. **After Phase 1 (WP-S, #78):** 108 published modules. Kernel: accounts 28 (B2 and B3 moved the vocabulary and the event port in), inference 12, security 7, data 6, observability 3. Tier: services 7. Blocks: knowledge 32, chat 10, memory 3, and agent, workspace, retention, billing and analytics 0. Every entry on every surface, kernel and block, has an importer outside its package. The last one without, the kernel's `accounts.events.activity`, stays published on purpose: it is the closed vocabulary of the kernel's event API, and every cost-ledger row carries an `Activity`. `knowledge.ingestion.bakeoff` now labels its run report with `Activity.OCR_BAKEOFF` instead of a copy of its wire value, which it had kept for a reason B3 removed: the enum used to live in analytics, above knowledge. The tooling under `tools/` imports it too. `pyproject.toml` and the module's docstring record why. **After WP-S part 2 (#94, #95, #96, WP-S2z):** 101 published modules. The blocks are knowledge 27, chat 8 and memory 3 (§3.2), and the kernel and the tier are unchanged. Other blocks import those 38 modules along 127 module-level importer→module edges, carried by 63 scoped consumer→module entries (importers outside the three packages, with the packages' own modules and the four process roles excluded). The same measure over that tree's 45-module surface at `caeb51fb`, before WP-S part 2, was 139, while edges into the three packages as a whole are unchanged at 57 — so the fall is the narrower surface, not a reduction in coupling.
- **On every surface but the tier's, the claim above is now held by tool, not by measurement** (FD3(b)). Each entry names a consuming package, so an entry whose consumer leaves fails `lint-imports` as unmatched, and a package that starts importing a published module it is not named for fails as broken (§4.1). Chat, knowledge and memory took this form in WP-S2z. The five kernel surfaces followed on 2026-11-03, generated from the import graph: their 56 published modules are named by 218 scoped consumer→module entries, which the graph carries along 557 module-level importer→module edges. Every one of the 56 has an importer outside its package. Two of those importers are not packages' descendants and are named exactly: `eulen.blocks`, a module, reaches `data.engine`, `data.redis`, `accounts.metering`, `accounts.pricing.vendors` and `inference.tools`; `eulen.data`'s own `__init__` reaches `observability.health`.
- **The tier's surface keeps the `eulen.** -> X` form.** Its claim is held by `tests/eulen/test_services.py`, which holds the tier's admission rule (§3.4).

### 2.4 Shared state

Process-level, in-memory:

| State | Where | Written by | Note |
|---|---|---|---|
| Settings singleton | `config.get_settings` (`lru_cache`) | first caller | frozen object; roles copy it with their `service_role` |
| Health registry | `eulen.observability.health.registry` | `data.register_dependencies`, `inference.runtime.register_inference_dependency` | emptied between tests by `tests/conftest.py` |
| Analytics sinks | `accounts.events.streams.register_streams` (module global; `analytics.streams` before B3) | `main` lifespan, worker `on_startup` | reached from requests, jobs and sweeps alike |
| Account-departure hook | `accounts.service.register_departure` (module global) | `main` lifespan | lets `accounts` call study groups and reference managers without importing them |
| Agent reads (Phase 1, B6) | `chat.agent_reads.register_agent_reads` (module global) | `main` lifespan, filled with `agent.queries.AgentQueries` | lets the Dashboard, the recap, the exports, a turn's skill catalogue and a thread's read (its working Deep Research runs) read `agent` without importing it |
| Attachment references (Phase 1, B5) | `chat.attachment_references.register_attachment_references` (module global) | `main` lifespan, filled with `workspace.reference_export.StoredReferences` | lets the attachment routes export a paper's reference list without importing `workspace` |
| Per-process runtimes | `app.state.<name>` (API), the worker's `ctx` keys | lifespan, `on_startup` | the worker enumerates its keys in `APPLICATION_CONTEXT_KEYS` |
| Function caches | `lru_cache` in `inference.tokens`, `agent.scheduling`, `knowledge.external.sanitize`; `ocr.register_heif` | first call | pure caches |

Durable, shared by every process: Postgres (§2.5), Redis under one key namespace (`eulen.data.redis.KeyRole`: queues, buckets, admission, streams, cache), object storage under `StoragePrefix`, and `due_work`. That is the one table infrastructure owns: every block's recurring work is a row there, claimed by the scheduler.

The two module-global hooks (`register_streams`, `register_departure`) are inversion points: a lower package exposes a slot and the composition root fills it. They are the pattern B3 and B4 should follow (§4.3), not debt. Phase 1 added two more of the same shape, and a family of constructor-injected ports filled in `worker.py`'s `on_startup`: `agent.tasks.TaskCardSets`, `knowledge.jobs.StalledLibraryItems` and `StalledAttachments`, and `analytics.account_export.AccountRows` (D6). In each one, the consumer declares the port in its own words and the composition root fills it.

### 2.5 Database table ownership

74 mapped tables, every one owned by exactly one package (each defined in that package's `models` modules), plus `due_work` in `data`. This is Phase 0's table. Phase 1 moved models and not tables, so every table keeps its name, its rows and its Alembic history. B3 moved `outbound_events` and `memory_event_outbox` into `accounts` (§2.4's event port), leaving analytics only `account_exports`. B4 moved `notifications`, `notification_preferences`, `daily_activity` and `recaps` onto the platform tier (`eulen.services.models`, §3.4), leaving `retention` none. Measured on main `a820890b`: accounts 17, knowledge 13, agent 12, workspace 12, chat 7, billing 4, services 4, security 2, analytics 1, memory 1, data 1.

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

**Cross-block ORM reads**, where one block queries another's tables directly: workspace reads accounts, knowledge and chat models; agent reads chat, retention and workspace; retention reads chat and agent; memory reads chat; knowledge reads memory and workspace; analytics reads every block for the account export. Each one is an import in the baseline (§4.3), so the contracts already list them. Phase 1 put every cross-block read that ran against the layers behind a port the reader declares. The account export now takes agent's, workspace's and billing's rows from those blocks' own `account_rows` modules (D6), so no baseline entry remains for any of them. Moving the migrations into blocks is **not** proposed: one Alembic history across blocks is simpler, and the parallel-revision hazard is handled by a freeze rule (§8.1, F5).

**`eulen/data/migrations/environment/env.py` is Alembic's composition root, outside the contracts by construction** (FD5(a), 2026-11-01). Autogenerate reads `Base.metadata`, so `env.py` imports every block's models, `knowledge.external.models` among them, which no surface publishes. `environment/` has no `__init__.py`, so `grimp` never sees the file and no contract describes it. That is deliberate: it is a script Alembic runs, not a module any process imports, and bringing it into the graph would mean listing it as an allowed importer on every surface. It is also the only file the contracts do not see. `migrations/` and `versions/` are packages, so every migration is in the graph, and `alembic.ini` names the environment and the revisions separately (D8, 2026-11-05). Three tests in `tests/eulen/test_package_layout.py` hold it instead:
- `test_every_module_but_the_migration_environment_is_in_the_import_graph`: every other file in the contracts' root packages is in the graph, so `environment/` stays the only exception;
- `test_the_migration_environment_imports_every_mapped_model`: it imports every model, so autogenerate never proposes dropping a table;
- `test_the_migration_environment_imports_only_mapped_models`: it imports nothing else. Every `eulen` import is a module-level `from … import`; from the kernel it takes only `Base` and the two URL helpers; and the models it imports are exactly `MAPPED_MODELS`.

---

## 3. Boundaries

Four kinds of code, and the difference is what may change and who may plug in.

### 3.1 The kernel — fixed, never pluggable

| Package | Owns | Public surface today |
|---|---|---|
| `inference` | context assembly (`context`, `prompt`, `wire`), the one metered provider path (`metered`, `client`, `admission`), reasoning, structured output, token estimation | 12 modules |
| `accounts` | identity and the authorization boundary (`identity`, `dependencies`, `errors`), metering and the credit engine (`credits`, `buckets`, `ledger`, `metering`, `movements`, `fuse`, `pricing`), entitlement and subscriptions; since Phase 1, the vendor vocabulary (`pricing.vendors`, B2) and the event port (`events`, B3) | 20 modules (28 after Phase 1) |
| `security` | transport hardening, abuse and rate limiting, the secret box, signed requests, Turnstile | 7 modules |
| `data` | Postgres, Redis, object storage, `due_work` | 6 modules |
| `observability` | logging, redaction, Sentry, health | 3 modules |
| `config` | settings only (sibling of `eulen/`) | — |

**Never pluggable** is a property the code already has, and Phase 0 makes it explicit. Nothing reaches the provider except through `MeteredInference` (§0.3). The kernel manifest cannot be disabled (`FixedEnablementError`), and neither can the platform tier's (§3.4): a deployment that switched the tier off would start with the blocks' ports unfilled. Kernel packages may import no block (the `layers` contract). `IdentityProvider` (`eulen/accounts/identity.py`) is a port for vendor *portability* (§32.4), with one implementation chosen by decision. It is not an extension point, and nothing selects between identity providers at runtime.

**Two kernel-adjacent services live inside feature blocks today** and are the largest structural debt. The price catalogue's units (`analytics.vendors`, B2) and the event port (`analytics.outbox`, `streams`, `tinybird`, `activity`, B3) are imported by the kernel itself. They belong beneath every block, so they move into the kernel. **Resolved in Phase 1:** both now live in `accounts`, as `accounts.pricing.vendors` (B2) and `accounts.events` (B3), and the kernel imports no block.

### 3.2 The feature blocks

Each block is one package and declares itself in its own `manifest.py` (§5). The table gives each block's de facto interface, frozen by its `protected` contract, and the narrower target its Phase 1 owner works toward. The surface column is the one in force after Phase 1 (WP-S, #78; for chat, knowledge and memory, WP-S part 2); Phase 0's set follows it where it differed.

**Chat, knowledge and memory are at their target** (FD1(a), 2026-11-01). The target column for those three is the evidence-based layout the founder approved for WP-S part 2, measured from the import graph. It replaced this table's earlier targets. Those targets could not be reached: they would have made two ports private, and a port is public by construction. They would also have closed 19 modules that each have a legitimate downward consumer, behind a facade with a single user. A module stays public when it is one of these:
- a port the block declares;
- the block's runtime;
- an operations module other blocks call;
- the table vocabulary other blocks query read-only;
- a value vocabulary that crosses the boundary in a signature.

Each entry names the blocks that consume it (FD3(b), §4.1).

| Block | Owns (§ of the architecture) | Frozen public surface | Target interface |
|---|---|---|---|
| `chat` | threads, turns, attachments, streaming, post-turn jobs (§7, §8.6, §11.3) | 8: `agent_reads`, `attachment_references`, `attachments`, `conductor`, `models`, `schemas`, `service`, `streaming`. #78's set also had `router` and `turn`; Phase 0's had `ingestion` and `runtime` and neither port | **reached** (WP-S2a, #95): the two ports (B5, B6); `service` (the message DAG, delivery, sharing, `wire_history`), `conductor` (the turn queue's `publish_turns`, `depart`) and `streaming` (streams and events, with the SSE constants); `models` and `attachments` read-only; `schemas` (`ThreadPage`, `ThreadResponse`, the page sizes). `router` and `turn` are private |
| `knowledge` | retrieval, sources, citations, corpus, ingestion pipeline (§10) | 27: `runtime`, `retrieval`, `sources`, `passages`, `citations`, `routing`, `scope`, `silos`, `events`; `corpus`, `models`, `lifecycle`, `reembed`, `ranking`, `text`; `ingestion.{upload, registry, runtime, metering, render}`; `external.{fetch, boundary, guard, sanitize, credibility, preprints, preprint_resolution}`. #78's set had 32 | **reached** (WP-S2b #94, WP-S2c #96): grounding a turn, the corpus, the upload door both upload stores share, and reading external content. `ingest` (a process entry), `library` (a `retrieval-sources` implementation), `ingestion.ocr` (a `document-engines` implementation), `ingestion.pipeline`, `ingestion.grobid` and `external.firecrawl` are private |
| `memory` | the memory panel and lifecycle (§11) | 3: `lifecycle`, `models`, `service` | **reached**: `service`, `models`, and `lifecycle` as the judge's vocabulary `chat.jobs` drives. B7 moved the turn-row rules into `chat.jobs` rather than into `memory`, so `lifecycle` stays public (FD2(a)) |
| `agent` | Deep Research, Council, tasks, skills, study groups (§12–§16.5) | none to other blocks. Phase 0's set was `models` and `skills`; B6 and D6 replaced both readers with ports | reached: the query interface over runs is `chat.agent_reads` (B6), and the skill catalogue read is beneath `chat` |
| `workspace` | Library, Writer, cards, diagrams, exports, reference managers (§16) | none to other blocks. Phase 0's set was `card_generation`, `cards`, `diagrams`, `models`, `pagination` and `reference_export` | reached: card sets, Library reads and reference lists are behind D3(a)'s ports, and `diagrams` and `pagination` are on the tier (B5) |
| `retention` | Dashboard, streak, recap (§17) | — (B4 moved delivery, its rows and the task-label rule beneath the blocks) | — |
| `billing` | Stripe, overage, institutional seats (§19) | none to other blocks. Phase 0's set was `admin` and `models` | reached: B9 and D6 |
| `analytics` | Track A feed, reconciliation, metrics, account export (§23, §25) | none to other blocks. Phase 0's set was 6 modules | reached: B2 and B3 moved the kernel halves out |

### 3.3 Extension points

Places where implementations plug in behind a protocol the owning package defines. Implementations at one point are interchangeable, and the `independence` contracts hold that for five of them.

| Point | Protocol (owner) | Implementations | Enabled by | Contract |
|---|---|---|---|---|
| Model-visible tools | `ToolDefinition` / `ToolRegistry` (`eulen/inference/tools.py`, kernel) | the research search (`agent.research_tools`) | always on | declared in the agent manifest's `tools` |
| Retrieval sources | `Source` (`eulen/knowledge/sources.py`) | book library and personal material (`knowledge.library`), `external.academic`, `external.papers`, `external.websearch` | per source, in `knowledge.runtime` | `retrieval-sources` (kept) |
| Academic providers | `AcademicProvider` (`eulen/knowledge/external/providers/__init__.py`) | arXiv, CORE, Crossref, DataCite, DOAJ, OpenAlex, PubMed, Semantic Scholar, Springer | keys, `disabled_retrieval_providers` | `academic-providers` (kept) |
| Web search | `WebSearch` (`eulen/knowledge/external/websearch.py`) | DeepSeek's Search API, Brave, Tavily, in that order | `web_search_providers`: the chat credential and two fallback keys | inside one module today |
| Fetch rungs | `FetchLadder` (`eulen/knowledge/external/fetch.py`) | `curl_cffi`, Firecrawl, hosted browser | key or URL, **and** a catalogued price | — |
| Reranker | `Reranker` (`eulen/knowledge/rerank.py`) | hosted route, in-process `rerankers` | `retrieval_reranker_*` | — |
| Document parsers, OCR engines | `DocumentParser`, `OcrEngine` (`eulen/knowledge/ingestion/parsers.py`) | Docling structural, plain/source, Azure OCR, local OCR, Grobid, transcription | accepted-type registry, import probe (§32.44) | `document-engines` (B11) |
| Visual embedder | `VisualEmbedder` (`eulen/inference/visual_embedding.py`) | the hosted route | `visual_embedding_model` | — |
| Export renderers | — (one module per format) | DOCX, PDF, PPTX, XLSX | always on | `export-renderers` (B12) |
| Reference managers | — (one module per vendor) | Zotero, Mendeley | client id and secret, encryption key | `reference-managers` (kept) |
| Mail | `Mailer` (`eulen/services/mail.py`) | the email API | `email_api_key` | — |
| Diagram rendering | `DiagramRenderer` (`eulen/services/diagrams.py`, platform tier) | the diagram browser (`MermaidRenderer`) | `diagram_render_browser_url` | — (one implementation; B5 made it the point, on the tier per D1(b)) |

**Config enablement and availability, lifted onto the manifest (WP-E).** Every "Enabled by" cell above is a configuration fact, and whether an implementation can actually run is its own answer: a provider's `available()`, a fetch rung's `is_configured`, a price in force, an SDK that imports. WP-E keeps each answer where it is and lifts the inventory: each block's manifest declares the implementations behind the points it owns (`BlockManifest.extensions`, §5.1), and each role reports the ones it built, read from the collaborators it built (`ReportsExtensions`), in one `Extensions assessed` line (`assess_extensions`). Asking anywhere else would restate the rule, and asking in a process that does not build an implementation would answer for a different image (§32.44). Two tests hold the lift. Across both roles, built for real, the names reported are exactly the names declared (`tests/eulen/test_extensions.py`). And a reported name no manifest declares stops the process (`UndeclaredExtensionError`). Model-visible tools and the export renderers are always on, so they declare nothing.

**D5, applied (founder's decision of 2026-10-29, the (a) list settled under the delegation of 2026-10-30).** An extension a role built that cannot run is started without, and the line says so: (b). Production refuses to start without an extension it cannot honestly run without (`Unavailable.REFUSES`, `RequiredExtensionError`): (a). Outside production the role starts and warns. The (a) list is **hosted OCR and, since founder decision D20 of 2026-11-23, the account emails** (`account_email`, the kernel's: `eulen/accounts/send_email_hook.py`, architecture §32.115). A sign-up confirmation or a password reset has no second channel, so an `api` with no hook secret, no client origin or no mail provider would accept sign-ups nobody could confirm; it refuses instead, and outside production the hook answers that it cannot send rather than pretending to. Hosted OCR keeps failing closed at two levels: its endpoint and key are required settings (`config/production.py`), and the role that builds the ingestion layer refuses when the engine itself cannot run, for example because its SDK is missing from the image, which settings cannot see. Every other extension degrades honestly by a decided design:
- academic providers, the papers and web rungs, the fetch rungs and the reranker are skipped and recorded (§32.44, §32.71);
- a document route that cannot be served is not offered (§7.6);
- a notification without its email is still the durable row and the stream (`services/mail.py`) — the account emails, which have no row and no stream, are the (a) entry above;
- a diagram without its picture carries its source (§16.4.1);
- an unconfigured reference manager is not offered;
- the visual embedder's absence leaves the hybrid ranking unwrapped.

None of these is "appears to work while doing something else", which is the test `config/production.py` sets for refusing.

### 3.4 The platform-services tier

A twelfth package, `eulen/services/`, holds the code two or more blocks need and no block owns (D1, decided by the founder on 2026-10-29 as option (b)). It sits in the `layers` contract between the blocks and the manifest type: beneath every block, so each of them reaches it downward, and above `eulen/blocks.py`, whose `BlockManifest` its own manifest declares itself with.

**The admission rule, and it is the whole rule.** A service enters only if **two or more blocks need it** and **it needs nothing from any block**. Both halves are held by tool rather than by intention. The `layers` contract refuses an import from the tier into any block, because the tier is beneath all of them. `tests/eulen/test_services.py` reads the `services-surface` contract's `ignore_imports` and fails unless every module on that frozen surface has at least two block importers — import-linter can forbid an edge but cannot count callers, so the first half is held against the source tree. Anything else entering the tier needs the founder's approval. **One amendment, the founder's of 2026-10-30:** an admitted service that imports a module counts as one of that module's needs, but only if that service stands on two block needs of its own. That way two tier modules cannot admit each other (`test_a_service_counts_as_a_need_only_on_two_block_needs_of_its_own`).

- **Admitted now:**
  - What B4 moved: §17.4's notification delivery, the notification row and its preferences, the two product-fact rows, the one `Retry-After` parser and the one task-label rule. Needed by `agent`, `analytics`, `billing`, `knowledge`, `workspace` and `retention`.
  - What B5 moved, each on the founder's approval of 2026-10-30:
    - §16.4.1's diagram renderer (`services.diagrams`, with its Mermaid assets under `eulen/services/assets/`). Needed by `agent`, `chat` and `workspace`.
    - The pagination cursor (`services.pagination`). Needed by `agent` and `workspace`.
    - The XML-safe text rule (`services.xml_text`). Needed by `workspace`'s export writers and by the admitted renderer, under the amendment above.
- **The evidence for pagination, as the approval required (measured on main `a820890b`):**
  - Every import statement in the file, read from the AST at every position (module level, inside functions, under `TYPE_CHECKING`), is the standard library, `fastapi`, `sqlalchemy`, and `eulen.accounts.errors`.
  - grimp's transitive closure reaches `accounts` and `data` only, with no module in a block or above the tier.
  - Its importers are `agent.router` and six `workspace` modules.
  - `xml_text` imports the standard library only. The renderer reaches `xml_text` and nothing else of Eulen; it imports `playwright` only under `TYPE_CHECKING` and inside its drawing function.
- **Refused by the rule, and this is the rule working:** card sets and Library reads need `workspace`'s models, and `workspace.reference_export` reads `knowledge.models`. None of them may enter. They stay in `workspace`, reached through ports their consumers declare (D3(a), landed in Phase 1): `agent.tasks.TaskCardSets`, `knowledge.jobs.StalledLibraryItems` and `chat.attachment_references`.

**What it is built from.** The kernel — `inference`, `accounts`, `security`, `data`, `observability` — and `eulen/blocks.py`, and nothing else. It is not an extension point (§3.3): an extension point is where interchangeable implementations plug in behind a protocol, and a platform service is one implementation several blocks call. The diagram renderer is both at once — B5's port is its extension point, and the renderer behind the port is what moves here.

**What does not move.** `retention` keeps the Dashboard, the streak and the recap; only what delivery needs moves out. The move changes no table and adds no Alembic revision: the models move and the tables keep their names and rows.

---

## 4. Contracts

### 4.1 What is enforced

`[tool.importlinter]` in `pyproject.toml` holds 22 contracts, run as `lint-imports` in CI's lint job and in pre-commit:

1. **`config`** (forbidden): `config/` imports nothing from `eulen/`.
2. **`layers`** (layers, exhaustive over `eulen/`). From the top:
   - `main | scheduler | console`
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
3. **Fourteen surface contracts** (protected), one per package. Another package may import only that package's frozen public modules (§3.2). The process roles and the registry are allowed to import everything. **Every surface but the tier's names each entry's consumers** (`"eulen.agent.** -> eulen.chat.conductor"`, FD3(b)). A consumer that is a module, or a package's own `__init__`, is named exactly (`"eulen.blocks -> eulen.data.engine"`), because `X.**` matches only `X`'s descendants. An `eulen.** -> X` entry is also matched by `X`'s own package, so it can never go unmatched. A scoped entry can, and it does when its consumer leaves; a package it does not name breaks the contract. Both directions were mutation-checked each time the form was adopted: for chat, knowledge and memory in WP-S2z, and for the kernel on 2026-11-03.
4. **Five extension-point contracts** (independence): academic providers, retrieval sources, reference-manager vendors, document engines, export renderers.
5. **`console`** (forbidden): the staff console (`eulen/console`) is a separate service run from this tree, not a process role of the API (founder, 2026-12-28). It imports the kernel's `observability` and `security` and nothing else in `eulen/`, directly or indirectly: no entry point, registry, block, tier, or kernel package that opens a connection. It is an allowed importer of those two surfaces only.

`TYPE_CHECKING` imports count. The contracts see every module in `eulen/` and `config/`, the 55 migrations included, and the one exception is `env.py` (§2.5). So the `layers` contract alone holds the two cross-cutting packages. It does so more strictly than `tests/eulen/test_package_layout.py`'s older AST check did, indirect imports included, and D8 removed that check (§7).

Both directions were checked when the contracts were written: all 20 hold on `main`, and removing one baseline entry or one public module breaks the contract it belongs to. Phase 1 added the fourteenth surface (`services`, WP-P), so `lint-imports` ran 21, and the staff console's contract makes 22. Since D6, the `layers` contract holds with an empty `ignore_imports` list, and so do the five extension-point contracts. A new upward import therefore fails with nothing to hide behind.

### 4.2 Changing them in Phase 1

- **Resolving a violation:** remove its `ignore_imports` line in the same change. A stale line fails the run (`unmatched_ignore_imports_alerting = error`), so forgetting is impossible.
- **Adding a violation:** never. A change that needs a new upward import is a design question for the block's owner and the kernel's, not a baseline entry.
- **Growing a surface:** an edit to that package's `ignore_imports`, in the pull request that needs it, with the reason in the description. On the scoped surfaces (every surface but the tier's), a new *consumer* of an already-published module is the same edit: one line naming that package. A consumer that stops importing a module removes its line, or the run fails as unmatched.
- **A new module or package:** give it a layer. The contract is exhaustive, so it fails until you do.

### 4.3 The violation catalogue

80 direct imports at the start of Phase 0. Six were resolved in Phase 0 itself, which leaves 71 in `layers` and three in the extension-point contracts. Phase 1 has since resolved every family, so `layers` holds **0**. The extension-point contracts are empty as well, because B11's hoist removed their last three. Order of the last 26: B7 and D4 (#64) → 18, B5's moves onto the tier (#70) → 11, B8 (#73) → 9, B9's skill review (#75) → 8, D3's ports (#74) → 3, and the account export's port (D6) → 0. Every step proved the route table and OpenAPI unchanged (F7, §8.1). The one deliberate OpenAPI change is #70's: 4 of 4,271 leaves, the descriptions of four list endpoints, now name the pagination module where it lives. Each family is named by what has to move or be put behind a port. Counts are direct import edges.

| ID | What | Edges | Fix | Work package |
|---|---|---|---|---|
| B1 | Six routers imported `eulen.worker` for `queue_for` | 6 → **0** | **Resolved in Phase 0**: they read `queue_of` from their runtime, as `ChatRuntime` already did | — |
| B2 | `analytics.vendors` (`Vendor`, `VendorUnit`) is the price catalogue's unit vocabulary, imported by accounts (4), knowledge (9) and agent (3) | 16 → **0** | **Resolved in Phase 1**: the vocabulary lives in `accounts.pricing.vendors`, beneath every importer, and the manifest's `vendors` field is `frozenset[Vendor]` | — |
| B3 | The transactional outbox and stream sinks (`outbox`, `memory_outbox`, `streams`, `tinybird`, `activity`), imported by accounts, knowledge, memory and billing | 9 → **0** | **Resolved in Phase 1**: they live in `accounts.events` — the only layer position above `accounts.pricing` and below every importer; analytics keeps delivery, reconciliation and the export | — |
| B4 | Notification delivery and its row (`retention.notifications`, `models`), the `Retry-After` parser and the task-label rule, used by agent (8), analytics (3), billing (2) and workspace (1) | 14 → **0** | **Resolved in Phase 1**: they live in `eulen.services` (§3.4), which imports the kernel and nothing else; `retention` keeps the Dashboard, streak and recap, and its public surface to other blocks is empty; the models move and the tables do not | — |
| B5 | Diagram rendering and helpers in `workspace` (`diagrams`, `pagination`, `reference_export`), used by chat (5) and agent (3); agent tasks building card sets and the corpus sweep reading Library rows (5) | 13 → **0** | **Resolved in Phase 1** (#70, #74, D6). Per D1(b), the renderer, the pagination cursor and the XML-safe text rule moved onto the tier (§3.4); `DiagramRenderer` is the extension point (§3.3). Per D3(a), each consumer declares the workspace operation it needs: `agent.tasks.TaskCardSets`, `knowledge.jobs.StalledLibraryItems`, `chat.attachment_references`. `reference_export` stays in `workspace`, because it reads `knowledge.models`. The account export takes the workspace's rows through `workspace.account_rows` (D6) | — |
| B6 | `agent.models` and `agent.skills` read by chat, retention, workspace and analytics | 6 → **0** | **Resolved in Phase 1**: `chat.agent_reads` declares the `AgentReads` port and `agent.queries.AgentQueries` fills it from the composition root, so five of the six edges are gone and the skill catalogue read moved beneath `chat`. The sixth, the account export's read of `agent.models`, closed with D6: the export takes agent's rows through `agent.account_rows` | — |
| B7 | memory and knowledge reach up into chat (memory reads a turn's messages, the memory router uses chat's runtime, the attachment job and corpus sweep act on chat rows) | 5 → **0** | **Resolved in Phase 1** (#64). The attachment ingestion job takes chat's ingestor as a structural protocol (`knowledge.ingestion.jobs.AttachmentIngestor`). The memory panel's schemas live in `memory.router`. The turn-row rules (`candidate_from`, `stale_turn`, `claim`) moved verbatim into `chat.jobs`, beside the job that applies them. The panel asks for a fact's embedding through `MemoryRuntime`, which `main` binds. The stalled-ingestion sweep ends chat's rows through `knowledge.jobs.StalledAttachments`, which `worker.py` fills with `chat.ingestion.AttachmentStore` | — |
| B8 | knowledge reaches up into memory (the re-embed sweep; the offline memory harness under `knowledge.evaluation`) | 5 → **0** | **Resolved in Phase 1** (#64, #73). The harness moved under `tools/` (D4(b)). The re-embed command and its facts' half live in `memory.reembed` (`python -m eulen.memory.reembed`), which reaches `knowledge.reembed`'s corpus half downward | — |
| B9 | `agent.router` uses billing's signed-request model; the account export reads billing rows | 2 → **0** | **Resolved in Phase 1** (#72, #75, D6). `security.signed_requests.verify_operator` is the single verifier for all 12 signed machine routes, each carrying exactly one check: billing's administrative routes 5, `agent.router`'s skill review 3, and analytics 4. Billing (`billing/admin.py`) and agent (`agent/router.py`) build their refusal with the kernel's `operator_signature` dependency factory. Analytics' two dependencies (`analytics/router.py`'s `require_track_a` and `require_operator`) call `verify_operator` directly and then apply the per-credential rate limit, which fails closed with a 503 (founder 2026-10-25, #54). `operator_signature` was added under F3, additive only. The export takes billing's rows through `billing.account_rows` | — |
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
| `jobs` | the ARQ jobs the block's work runs as, each a `QueuedJob(job, queue)` naming the `JobQueue` class that runs it (WP-J, §8.1 F4's amendment of 2026-10-30) | worker startup and test: the queue registry is derived from these, once each, each defined in its block |
| `schedules` | the seeders the scheduler runs at boot | test: every `ensure_*_schedules` in the tree is listed, once, by its block |
| `settings` | the `AppSettings` fields the block owns. Unclaimed fields are the kernel's | test: each claimed field exists, is claimed once, is read by its block or the process roles, and by no other package except the log redactor |
| `tools` | model-visible tool declarations | test: unique names |
| `prompts` | modules that declare the text they put in front of the model (a `## Model Experience` block) | test: exactly the modules carrying a block, each inside its block. At Phase 0 that was `[tool.eulen.model_experience].paths` and seven more (D9). #64 listed the seven and #102 listed D7's three, each with a re-measure, so it is now exactly that list. That re-measure went stale on 2026-11-05: two of D7's three modules changed with #106's bound doubling, so the shipped record is deferred, not current (§7 D9) |
| `actions` | metered actions charged for the block's work, each held at its bound by the kernel | test: every `Action` belongs to exactly one block |
| `vendors` | vendor billing units the block incurs | test: each is a catalogued `Vendor` value |
| `requires` | modules the block imports lazily and cannot run without | the startup check (§5.3) |
| `needs` | the feature blocks the manifest cannot run without: those it imports, those whose jobs it dispatches by name, and those whose objects the composition roots hand it | the startup check (§5.3); measured by `tests/eulen/test_block_needs.py` |
| `extensions` | the implementations behind the extension points the block owns, each with D5's answer for when it cannot run (§3.3) | each role's `assess_extensions`; `tests/eulen/test_extensions.py` holds the list to what the roles report |
| `enabled` | a predicate over the settings | the startup check; a fixed kind (`KERNEL`, `PLATFORM`) cannot have one |

Phase 0's settings claims: knowledge 52, agent 29, workspace 14, billing 14, analytics 10, chat 8, retention 2, memory 0. That is 129 of `AppSettings`' 213 fields. The other 84 are the kernel's: identity, abuse, the inference provider, embeddings, text search, worker topology, and the fields several blocks share.

Measured on main `a820890b`, after the moves: knowledge 52, agent 30, billing 13, workspace 12, chat 8, services 4, analytics 4, retention 0, memory 0. That is 123 of 213, leaving the kernel 90. `AppSettings` now has 216 fields: #106 (2026-11-05) added the three kernel-owned `inference_stream_deadline_seconds_medium`, `_high` and `_max`, so the same 123 claims leave the kernel 93. B3 left analytics' six stream-sink settings (the analytics API URL, its token and four datasources) with the kernel's event port. B4 took retention's mail settings onto the tier, and B5 took the diagram browser's. B9 moved `skill_review_api_secret` from billing to agent, the block whose route verifies it. #159 (2026-12-08) left the Deep Research run caps, `deep_research_plus_run_cap_per_5d` and `deep_research_pro_run_cap_per_5d`, with the kernel: `accounts.entitlements.deep_research_run_cap` reads them, because the capabilities endpoint publishes them and `eulen.agent.deep_research` refuses a run past them, and accounts cannot import agent.

### 5.2 The registry

`eulen/registry.py` imports every manifest by name and lists them in mount order:

> kernel, services, chat, memory, billing, agent, workspace, retention, analytics, knowledge

Explicit imports, not discovery, so `mypy`, `lint-imports` and the dead-code gate (`tools/unused_code.py`) all see every block. A block not imported there exists in no process. Every process role reads the registry:

- **`api`** mounts `mounted_routes(...)`.
- **`scheduler`** runs `seeders(...)`.
- **The worker** derives its registry from the manifests: `queue_functions(...)`.

Which queue class runs a job remains the worker's decision (§24.2, process topology). Moving it into the manifest is WP-J.

**WP-J landed in Phase 1 (#69, #71).** `JobQueue` moved beneath the blocks, into `eulen/blocks.py`, and each manifest's jobs name their queue (§5.1). `QUEUE_FUNCTIONS = queue_functions(MANIFESTS)` is the map a dispatch is named from (`queue_for`). A worker process registers `queue_functions` of the **enabled** manifests only, and refuses by name a queue that registry leaves empty. Which class a job belongs to is now the block's statement about its own work; which queues run in which process (`SERVED_WITH`) is still the worker's.

### 5.3 The startup check — enablement never implies availability

`require_available(MANIFESTS, settings)` runs in every role before anything is served: before routes are mounted, before seeding, before a worker starts. It works through three states:

- **Disabled.** If a block's `enabled` predicate is false, the block is disabled, and absent everywhere: its routes are not mounted, its schedules are not seeded, the work it already scheduled is not dispatched, its jobs are not registered, and no role builds its runtime.
- **Unavailable.** If an enabled block's `requires` modules cannot be located (`find_spec`, the probe §32.44 already uses), it is unavailable. The process **refuses to start**, naming every such block and module (`UnavailableBlocksError`). This is the "a missing dependency is a boot failure" posture `config/production.py` takes for secrets, applied to what is installed.
- **Needed but left out.** If an enabled manifest, the kernel's and the tier's included, `needs` a block that is disabled or registered nowhere, the process **refuses to start**, naming each pair, for example "chat needs agent" (`DisabledDependencyError`). It is asked after unavailability, which names what to install.
- **Available.** Everything else.

Each role logs one `Blocks assessed` line listing what is enabled and what is disabled.

Today every block is enabled and none lists a lazily imported requirement. Each block's hard dependencies are module-level imports, which fail before any check could run, and its optional ones belong to extensions that degrade per §32.44. So the check passes in every profile, and a test proves it does. Its job is to be the one mechanism a block made optional, or an extension lifted onto the manifest (WP-E), inherits instead of inventing its own.

**What "disabled" means, decided by the founder on 2026-10-30, and how each part is held.** The ruling, verbatim: "A disabled block has no routes, schedules, jobs or runtime. A block that needs a disabled block's port refuses to start and names both. require_registered stays as an independent boot check of the derived registry." The founder delegated how it is carried out the same day, and each part is now code with its tests:

- **"Refuses to start" stops the process**, in every role, before anything is built or served. A monolith has no block that starts by itself. Switching the dependent off as well would remove a block that configuration enabled without anyone choosing that, which is the silent fallback §32.66 refuses everywhere else.
- **"Needs" is a manifest field.** `needs` names the blocks a manifest cannot run without, directly: those its modules import at run time, those whose jobs it dispatches by name, and those whose objects the composition roots hand it. `tests/eulen/test_block_needs.py` measures all three: the import graph, every string naming another block's job, and a walk of every object both roles hold once built. It then holds each manifest's `needs` to exactly what it measured, so a dependency added in code without the entry fails, and so does an entry nothing uses any more.
- **"No schedules" covers what was already scheduled.** The dispatcher does not claim a disabled block's rows (`withheld_jobs`). They stay in `due_work`, unclaimed and unleased, a student's scheduled task included, and resume when the block is enabled again. Dispatching them would fail each one in a worker that registers no such job, and delete its row.
- **"No runtime":** the API's lifespan and a worker's startup build none of a disabled block's collaborators. A test disables each block that can be disabled, walks both roles, and finds nothing of it, against the enabled build that does.

**Which block can be disabled today.** The measurement answers it. The kernel needs billing, whose Stripe catalogue is the plan source the capabilities endpoint reads, and agent and workspace, whose account departures it runs. Those three reach chat, knowledge and memory, and chat dispatches retention's activity job by name. The tier's notifier is built on chat's notification stream, so every block handed it needs chat too, billing's seat sweep among them. That leaves **analytics** as the one feature block a deployment can switch off and still start. Disabling any other stops every role, naming each manifest that needs it. So analytics is the one runtime the composition roots leave out when disabled, and `test_analytics_is_the_one_block_a_deployment_can_disable` pins the set: a change that frees another block fails until its runtime can be left out too. No feature block defines an `enabled` predicate yet. The mechanism is complete for the first one that does.

### 5.4 The worker's registry check

The worker's queue registry is static, so a disabled block's job would still be registered. `require_registered` refuses that, as well as any job registered but declared by no block, and any job declared but registered on no queue. It turns a forgotten registration into a named boot failure rather than work that silently never runs.

Since WP-J the registry is derived rather than static. `require_registered` stays, by the founder's ruling of 2026-10-30, as an independent boot check of what the derivation produced. It refuses three things: a registered job no block declares, an **enabled** block's job no queue registers, and a disabled block's job that is present. "Declared but registered on no queue" is asked of the enabled blocks only, because asked of every block's jobs it would refuse any deployment that disabled one.

### 5.5 What Phase 0 proved about the wiring

- The API's flattened route table was dumped before and after mounting moved to the registry: path, methods, name, endpoint and `include_in_schema` for all 140 routes and 19 routers. The two dumps are identical, and `openapi.json` is byte-identical.
- 34 jobs are registered and 34 declared, a one-to-one partition. All 10 seeders are present.
- `python -m eulen.worker` imports the registry without loading a second copy of `eulen.worker`. That double load is the hazard B1's resolution removed: a router importing the worker that runs as `__main__`.
- `tests/eulen/test_blocks.py` was mutation-checked. Claiming a kernel-read setting, claiming a field another block reads, dropping a router, dropping a seeder, leaving an action unowned, and dropping a listed or an unlisted prompt module each fail their test.
- The Model Experience list was deliberately left unchanged. Adding the seven unlisted declaring modules would change the hold record's fingerprint. That was tried in Phase 0, failed the record's own test, and was withdrawn (D9). Phase 1 listed them with a re-measure (§7).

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

**Phase 1.** Every merge to `main` runs the full push gate: the whole suite, no test selection, with the coverage floor and Retrieval Tier 1. All of Phase 1's merges passed it. Two points on the way:

| `main` | Tests | Coverage | Retrieval Tier 1 | Run |
|---|---|---|---|---|
| `4fe933d0` (B5's tier moves, WP-J, B9's kernel factory) | 10,818 passed | 95.09% | `breaches: []` | 40994413088 |
| `a820890b` (B8, B9's skill review, the test fixes, D3's ports; `layers` 3) | 10,822 passed | 95.09% | `breaches: []` | 41009033802 |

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
| D7 | Model-visible text with no Model Experience declaration: `eulen/agent/tasks.py` (deadline-prep instruction and delimiters), `eulen/workspace/drafting.py` and `eulen/workspace/card_generation.py` (drafting and card prompts). Bake-off and harness prompts (`eulen/knowledge/ingestion/candidates.py`, `tools/evaluation/relevancy.py`) are offline | (a) write the declarations before Phase 1 freezes; (b) assign them to the agent and workspace owners as Phase 1 entry work | (b), as a freeze criterion for those two blocks (F6). A declaration needs each prompt's token and cache effect measured, which the owners are best placed to do |
| D8 | Retire `test_package_layout.py`'s import check for the cross-cutting packages, now that the `layers` contract holds it more strictly | (a) keep both; (b) retire the older one | (a) until Phase 1 ends, since two gates on one rule cost nothing while the layers are moving. **Done (2026-11-05):** the migrations were brought into the graph, then the older check was removed (below) |
| D9 | Seven modules carry a well-formed Model Experience block but are missing from `[tool.eulen.model_experience].paths`: agent's `council`, `deep_research`, `research_tools`, `skills` and `toolloop`, and chat's `compaction` and `titles`. So the lint does not require their blocks, and the hold record's fingerprint, which is computed over exactly that list, does not cover them — although titling and compaction are part of the turn it measured. Listing them was tried in Phase 0 and withdrawn: it fails `test_the_shipped_record_describes_the_configuration_this_product_declares` until the record is re-measured, which is a paid calibration run (`calibrate=true`). Meanwhile `test_blocks.py` holds every declaring module to keeping its block | (a) list them in the next calibration run; (b) list them with a reconciliation declaration in the hold evidence; (c) leave the fingerprint as it is | (a). A change to the title or compaction prompt should make the record stale, and today it does not. **Done:** the seven with #64, D7's three with #102 (below) |

**Decided 2026-10-29, founder:** D1 **(b)** · D2 **(a)** · D3 **(a)** · D4 **(b)** · D5 **(b)** · D6 **(a)** · D7 **(b)** · D8 **(a)** · D9 **(a)**. The conditions attached to each are in the founder's message of that date and bind the package it gates.

**Decided 2026-10-29/30, founder, during Phase 1's second wave:**

- **F4, amended for WP-J:** a queue field only. Each manifest job names its `JobQueue` (`QueuedJob`), and the worker derives its registry. There is no startup-hook field; WP-R is done in the composition roots.
- **A disabled block is absent everywhere** (§5.3), and `require_registered` stays (§5.4).
- **The disabled-block ruling, carried out under the founder's delegation of 2026-10-30** (§5.3): "refuses to start" stops the process in every role; `needs` joins the manifest, measured by test (F4's third amendment); a disabled block's scheduled rows wait rather than being dispatched; and no role builds a disabled block's runtime.
- **WP-E, under the same delegation** (§3.3): extensions are lifted onto the manifest (`extensions`, F4's fourth amendment) and report their own availability where they are built. D5's (a) list is hosted OCR alone, and every other extension degrades. WP-E gives no block an `enabled` predicate, so it changes nothing a disabled block's rules govern.
- **D7, done:** `agent/tasks.py`, `workspace/drafting.py` and `workspace/card_generation.py` declare their model-visible text. Each is measured with the request path's own tokenizer (`inference/tokens.py`), so no paid call was needed, and each is listed in its block's `prompts`. The founder required that they enter `[tool.eulen.model_experience].paths` only with D9's calibration run, and #102 added them there with it (below).
- **B5's tier admissions:** the pagination cursor, on the recorded evidence; the XML-safe text rule, with `test_services.py`'s counting amended; the renderer's assets, moved mechanically (§3.4). Nothing else is admitted.
- **B5's D3(a) ports:** go. D3(a) covers ports of that kind without further approval; a tier admission still needs one.
- **B9 (a):** one generic signed-request dependency factory in `security.signed_requests`. It is additive only (F3), with tests for its refusal path.
- **D6 (a), scoped to agent, workspace and billing.** Analytics declares the port, the three blocks contribute their rows, and the worker passes them in. The founder's conditions: every table that references `users` is either contributed or excluded with a reason, and the export's output is proven unchanged. The ordered extracts compile to byte-identical SQL, so equal statements in equal order give the same archive for any data.
- **WP-R (a):** described in §2.1.
- **`eulen/inference/prompt.py`'s docstring pointer** to the diagram module's old path is left as it is until the next hold-record re-measure. The module is fingerprinted and has no `_MODEL_FACING` extractor, so editing any of its text stales the record (D9's mechanism). **Fixed 2026-11-03** in #102, before D9's run, which measured the corrected file. Region A's text is unchanged.

**Decided 2026-11-01, founder, on the WP-S part 2 plan's five open decisions (FD1–FD5):**

- **FD1 (a):** the evidence-based 38-module target replaces §3.2's earlier targets (§3.2).
- **FD2 (a):** `memory.lifecycle` stays public, as the judge's vocabulary `chat.jobs` drives.
- **FD3 (b):** the chat, knowledge and memory surfaces name each entry's consumer blocks (§4.1). The kernel and tier surfaces keep `eulen.**`. **Extended 2026-11-03, founder:** the five kernel surfaces take the scoped form too, editing contract configuration only, never kernel source. The tier alone keeps `eulen.**`, held by `test_services.py`.
- **FD4 (a):** WP-S2c merged before D9's calibration run, so its edits to two D7 modules (`agent/tasks.py`, `workspace/card_generation.py`) cost no re-measure. D9's run followed (below).
- **FD5 (a):** `migrations/env.py` (`migrations/environment/env.py` since D8) is recorded as Alembic's composition root, outside the graph by construction and held by test (§2.5).

**D9, done (2026-11-04, #102, on the founder's decisions of 2026-11-03 and 2026-11-04):** D7's three modules are in `[tool.eulen.model_experience].paths`, and calibration run 41823358126 re-measured the hold record at `66231864`: 324 of 324 turns, no failed unit and no unit run again, with $0.6674 recorded over 1,989 calls. At today's prices a Low turn holds 4 credits (3 before), a Medium turn 6 (6) and a High turn 6 (7), each within the credit §18.5 says the percentile moves between runs. Uncalibrated they would hold 94, 96 and 99, as before. Four earlier runs produced no record. 41648773612 stopped at the provider's 402. 41667618582 and 41691030415 each lost `stat-multiple-testing|ar|medium` to a call that completed with no answer (`empty_response`). 41728242040 lost `chem-buffer-capacity|ar|high` when all three of its attempts reached the 900 s stream deadline (`inference_stream_deadline_seconds`). After the third, the founder approved `measure` running an `empty_response` unit again, as it already ran a `provider_unavailable` one (`RETRIED`, `tools/economics_calibration.py`). The tool is not fingerprinted, so no input of the record changed. The five runs recorded $3.2763 in all. **Tracked, with no code change, by the founder's decision:** at the 30 to 60 output tokens a second run 41728242040 measured, a High turn needs **1,067 to 2,133 s** to fill its **64,000-token** bound, against the 900 s deadline, so a High answer that uses most of its bound can fail a student the same way. (This paragraph first said 800 to 1,600 s for a 48,000-token bound, which is the *Medium* dial's: the High dial resolves through `LADDER` to wire `max`, whose bound is 64,000.) **Closed 2026-11-05 [DECIDED — founder]:** the three bounds the dial's positions reach were doubled — wire `medium` 32,000 → 64,000, `high` 48,000 → 96,000 and `max` 64,000 → 128,000; the internal wire `low` cap stayed at 16,000 — and each rung a dial reaches now carries a stream deadline sized to its own bound — 1,600 / 2,400 / 3,200 s, with 1,800 s as the fallback — so a rung's bound can always be filled before its clock fires (§20.5, `config/base.py`). **That left this record stale [DECIDED — founder]:** run 41823358126 measured these holds under the old caps, and two D7 modules changed with the doubling — `workspace/card_generation.py` (a claim lease raised above the longer call bound) and `workspace/drafting.py` (a docstring only). The record stays as measured and visibly stale rather than being re-derived or edited to look current; the paid re-measurement is deferred until the founder authorizes it explicitly. `test_the_shipped_record_describes_the_configuration_this_product_declares` skips under `eval/economics/holds/deferred_remeasurement.json`, and that skip holds only while the file matches the exact state it writes down — the record path and its sha256, the recorded configuration, and the drifted module set — so any further change voids it and the check is owed again.

**D8, done (2026-11-05, on the founder's decisions of that date):** the older check could go only once the `layers` contract saw everything it read, and at first it did not. `grimp` builds its graph from regular packages, and `eulen/data/migrations/` had no `__init__.py`, so of the 71 files the check read the contracts saw 16. The other 55 were the migrations under `versions/`. Both directions were mutation-checked. An import of a functional area added to a `data` or `observability` module, at module level, inside a function or under `TYPE_CHECKING`, broke `layers`. The same import added to migration 0001 left all 21 contracts kept. #104 first narrowed the check to the files outside the graph. The founder then chose to bring the migrations in and keep FD5(a).
- `env.py` and `script.py.mako` moved into `migrations/environment/`, which is not a package, and `migrations/` and `versions/` became packages.
- `alembic.ini` names the two directories (`script_location`, `version_locations`), both from `%(here)s`. Alembic now runs from any working directory, as the file already claimed.
- Every file in the contracts' two root packages is in the graph except `env.py`, which its own tests hold (§2.5). The probe in migration 0001 now breaks `layers` and the chat surface. An import of the tier inside a function in 0055, which the older check never forbade, breaks `layers`.
- The older check is removed. `test_every_module_but_the_migration_environment_is_in_the_import_graph` keeps the graph complete, so a directory without an `__init__.py` cannot hide a module from the contracts again.

---

## 8. Phase 1

### 8.1 Freeze criteria — what must hold before parallel work starts

- **F1 — Verified on CI.** The Phase 0 commits pass the full CI gate on `main`: the full suite and the coverage floor. They were pushed with `[skip ci]`, so this needs one approved full run (§6). **Held since Phase 1:** every merge to `main` runs the full push gate (§6).
- **F2 — The contracts are law.** `lint-imports` gates every change. A baseline entry is only ever removed; a surface grows only by a reviewed edit (§4.2).
- **F3 — The kernel is read-only to block agents.** The kernel's public modules (§3.1) keep their signatures. A kernel change, including the kernel halves of B2, B3 and B10, is a serial work package with one owner, merged before any block package that depends on it starts.
- **F4 — The manifest schema is frozen.** `BlockManifest`'s fields and `eulen/registry.py`'s order change only through one owner. A block agent edits its own `manifest.py` and nothing else of the mechanism. **Amended once, 2026-10-29 by the founder, for WP-P:** `BlockKind` gained `PLATFORM = "platform"`, so the tier (§3.4) is neither the kernel nor a feature block. The three values, the fixed/manifest-enablement rule and the registry order are held by `tests/eulen/test_blocks.py`; a fourth kind is another amendment, not a line. **Amended a second time, 2026-10-30 by the founder, for WP-J:** `jobs` holds `QueuedJob(job, queue)` rather than bare jobs. It is the one field change. No startup-hook field was added (§7). **Amended a third time, 2026-10-30 under the founder's delegation, for the disabled-block ruling:** `needs` names the blocks a manifest cannot run without (§5.3). **A fourth time, the same day and under the same delegation, for WP-E:** `extensions` declares the implementations behind a block's extension points (§3.3).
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

| Package | Scope | Depends on | Shares files with | Status |
|---|---|---|---|---|
| WP-B2 | `Vendor` into `accounts.pricing` | — (kernel, serial) | WP-B3 (`accounts/credits.py`), so run them sequentially | **done** (#65) |
| WP-B3 | the event port into the kernel | WP-B2 | WP-B2 | **done** (#65) |
| WP-P | the platform-services tier: the package, its layer and protected contract, its manifest and registry entry, the startup check, and the admission rule with the test that holds it (§3.4, D1(b)) | WP-B3 | `pyproject.toml`, `eulen/blocks.py`, `eulen/registry.py`, both documents, `test_package_layout.py` — kernel and shared files, one owner | **done** (#65) |
| WP-B10 | the effort vocabulary beneath metering and inference | — (kernel, serial) | — | **done** (#63) |
| WP-B4 | notification delivery beneath the blocks | D1, WP-B3 | WP-B6 (`agent/tasks.py`) | **done** (#66) |
| WP-B5 | diagrams as an extension point; workspace operations for card sets and Library reads | D1, D3 | WP-B6 (`agent/router.py`, `agent/tasks.py`) | **done** (#70, #74; the export half with D6 in #78) |
| WP-B6 | an agent query interface; the skill catalogue read beneath chat | — | WP-B4, WP-B5 | **done** (#63; the export read with D6 in #78) |
| WP-B7 | the chat ↔ memory ↔ knowledge cycle (B7, B8) | D4 | — | **done** (#64, and B8's re-embed half in #73) |
| WP-B9 | signed requests to security; the export through billing | D6 | — | **done** (#72, #75; the export half with D6 in #78) |
| WP-B11 | extension helpers (B11, B12) | — | — | **done** (#63) |
| WP-J | the queue class into the manifest, so the worker derives `QUEUE_FUNCTIONS` (the `JobQueue` enum moves beneath the blocks) | — | `eulen/worker.py`, serial | **done** (#69, #71) |
| WP-R | per-block startup hooks, so each role builds only what it serves | WP-J | the process roles, serial | **done** (#77) |
| WP-E | config-gated extensions onto the manifest's availability (§3.3) | D5, WP-B2 | `knowledge/runtime.py` | **done** (#84): every extension declared on its block's manifest, reported by the role that builds it; D5's (a) list is hosted OCR, and the account emails since D20 (2026-11-23) |
| WP-S | each block narrows its frozen surface to its target interface (§3.2) | that block's B-items | that block only | **done**. #78 narrowed every block surface to its outside importers. Part 2 brought chat, knowledge and memory to their target interfaces (§3.2), with scoped entries: S2a #95, S2b #94, S2c #96, and S2z. Every other block's surface was already empty |

**What parallelises safely from day one:** WP-B10, WP-B11, WP-B6, WP-B9 (once D6 is decided) and each block's WP-S. **What is serial:** the kernel packages and the tier (WP-B2 → WP-B3 → WP-P → WP-B4), and WP-J then WP-R, which own the process roles. WP-B5 also waits for WP-P, because the renderer it moves has nowhere to go until the tier exists.
