# Evaluation of `getlago/lago` and getlago.com against Eulen

| Item | Value |
|---|---|
| Sources | https://github.com/getlago/lago ; https://getlago.com/ |
| Source revisions | `getlago/lago` `9144b1b638f3c67d954f2f7b7e37f0f77c642443` (2026-10-13T16:30:55+02:00), 167 tracked files. Its two submodules (`.gitmodules`: `api`, `front`) are pinned to `getlago/lago-api` `753abde3787f0931b4bf39df83b6a74960fe21a6` (2026-10-08T14:55:07+02:00, 7,247 tracked files) and `getlago/lago-front` `94911425749561bdce7696deb7bbeef044108e31` (2026-10-08T15:38:05+02:00, 3,435 tracked files); both were checked out at those revisions and are covered as part of the source. |
| Source licences | `getlago/lago`: AGPL-3.0 (`LICENSE`; `README.md:31, 212, 258`). `getlago/lago-api`: AGPL-3.0 (`LICENSE`). `getlago/lago-front`: `LICENSE` is the AGPL-3.0 text while `package.json` declares `"license": "MIT"`. `getlago/lago-api` gates features behind `License.premium?` in 106 files under `app/` and `lib/` (for example `app/services/wallets/update_service.rb:49`, `app/services/usage_monitoring/create_alert_service.rb:137, 147`). |
| Eulen revision | `origin/main` `da18230f9366baa45b7ed1577c615df272bc4dd1`; branch `research/lago`. Eulen is proprietary (`LICENSE`, `pyproject.toml` `license = "LicenseRef-Proprietary"`). |
| Eulen declared runtime | Python 3.13 (`.python-version`; `pyproject.toml` `requires-python = ">=3.13,<3.14"`); `uv.lock`; CI services `pgvector/pgvector:pg18` and `redis:8-alpine` (`.github/workflows/ci.yml:475, 496`). |
| Runtime used for execution | CPython 3.13.16, uv 0.11.32 (`uv sync --frozen`: asyncpg 0.31.0, SQLAlchemy 2.0.52, alembic 1.19.1, redis 5.3.1, FastAPI 0.141.1, pydantic 2.13.4, httpx2 2.12.0, pytest 9.1.1). PostgreSQL 16.15 with pgvector 0.8.1 built from tag `v0.8.1` (the package pgvector 0.6.0 lacks `halfvec`, which the schema needs); Redis 7.0.15. These two differ from the CI images (PostgreSQL 18, Redis 8). Go 1.24.7 with `GOTOOLCHAIN=auto` (fetched go1.25.0) for the source's Go tests. |
| Live service verification | getlago.com, doc.getlago.com, docs.getlago.com, swagger.getlago.com and api.getlago.com: `CONNECT` answered 403 by the session egress proxy (status log 2026-10-18T03:53Z) and `WebFetch` failed with DNS `ENOTFOUND`; no page of the site was fetched. Site content is known only from web-search result summaries (ledger 3.4). The Lago API was not run: no Docker daemon in the session, and `lago-api` requires Ruby 4.0.6 (`.ruby-version`) while the session has Ruby 3.3.6. |
| Evidence base used for measurement | Eulen's own application and test harness (`tests/conftest.py`, `tests/eulen/chat/conftest.py`, `tests/eulen/billing/test_webhook.py` fixtures) run against real PostgreSQL and Redis; synthetic PostgreSQL tables for the lock measurements. |

Classification rule applied to every item: a finding needs executed output, a measurement, or a traced code path with file and line; an item that conflicts with an Eulen `[DECIDED]` item is rejected with the conflict stated; no `[OPEN]` item in `AIMWARE_CONCEPT.md` or `EULEN_BACKEND_ARCHITECTURE.md` §33.2 is touched by any finding; the source licence is AGPL-3.0 and Eulen is proprietary, so every adopted idea is a native rewrite and no source file or text is used.

---

## 1. Findings

### F1 — Remove NUL bytes from free-text input before it reaches PostgreSQL

| Field | Content |
|---|---|
| What is useful | A single-purpose input normaliser that deletes the NUL character from selected string attributes on assignment, because PostgreSQL text columns cannot store it. |
| Where in the source | `getlago/lago-api` `app/models/concerns/null_byte_sanitizable.rb:3-14` (stated reason: a NUL byte reaching the adapter raises and surfaces as an unhandled 500), `:24` (`NULL_BYTE`), `:27-35` (`sanitize_null_bytes`, built on `normalizes`, deletes the character; optional blank-to-nil). Applied at `app/models/customer.rb:11, 197-201` and `app/models/metadata/customer_metadata.rb:10-13`, `app/models/metadata/invoice_metadata.rb:10-13`. The same source also refuses (rather than deletes) a NUL in a sign-in email or password (`app/services/users_service.rb:16`) and in an x402 payment field (`app/services/x402/settlements/verify_service.rb:75`). URL: https://github.com/getlago/lago-api/blob/753abde3787f0931b4bf39df83b6a74960fe21a6/app/models/concerns/null_byte_sanitizable.rb |
| Why | Eulen's request types strip surrounding whitespace and bound length but do not handle NUL: `TurnText` (`eulen/chat/schemas.py:65-68`), `FreeText` (`eulen/accounts/schemas.py:34`, composed into `ReferenceName` `:43` and `ProfileName` `:46`), memory content (`eulen/chat/schemas.py:493-495, 513-517`). `eulen/main.py:416` registers an exception handler for `ApiError` only. Eulen's one existing NUL removal is on thread titles (`eulen/chat/titles.py:114-125`, applied by `titles.safe` at `eulen/chat/schemas.py:79-89`). |
| How | Delete U+0000 (and no other character) from a string at the point a client string is accepted. Eulen is bilingual and `eulen/chat/titles.py:119-125` records that U+200C, U+200D, U+200E, U+200F and U+061C carry meaning, so the idea is NUL only, as in the source. |
| Proof 1 — executed on Eulen's real application | Real FastAPI app, real PostgreSQL 16.15 and Redis, provider answered in-process (`tests/eulen/chat/conftest.py` `answering_api`). Control values returned 200/201: a plain message (SSE stream accepted), profile `display_name`, `residence`, `university`, `major` set to `Ab`, memory `I study biology`. With a value containing U+0000 the call raised `sqlalchemy.exc.DBAPIError` wrapping `asyncpg.exceptions.CharacterNotInRepertoireError: invalid byte sequence for encoding "UTF8": 0x00` for: `POST /v1/threads/{thread_id}/messages` `content` (statement: `INSERT INTO turn_requests`), `PATCH /v1/me/profile` `display_name`, `residence`, `university`, `major` (four separate calls), and `POST /v1/memories` `content`. `PATCH /v1/threads/{thread_id}` `title` with U+0000 returned 200 with the stored title `xy` (the existing sanitiser). |
| Proof 2 — breadth | The application's OpenAPI document lists 121 operations; 33 of them take a free-form string in the body or query (extracted programmatically: string schemas without `format`, `enum` or `pattern`, resolved through `$ref`, arrays and nested objects). Four operations were executed (seven call sites, six of which raised). `POST /v1/documents`, `POST /v1/card-sets` (422, probe body lacked required field `kind`) and `POST /v1/study-groups` (403 `not_entitled`) were not reached; the other operations were not probed (ledger 3.4). |
| References | `EULEN_BACKEND_ARCHITECTURE.md` §26.3 (error envelope), §21.6 (upload safety; NUL already refused for text uploads at `eulen/knowledge/ingestion/sniff.py:154` and replaced in fetched HTML at `eulen/knowledge/external/sanitize.py:545`). |
| Exact target point | `eulen/chat/schemas.py:65-68` (`TurnText`), `:493-495` and `:513-517` (memory content types); `eulen/accounts/schemas.py:34` (`FreeText`); the remaining free-form string fields enumerated in Proof 2, among them `eulen/agent/schemas.py:295, 306, 392`, `eulen/workspace/library_router.py:77, 85`, `eulen/workspace/card_generation.py:113`. |
| Adoption type | Native rewrite (enhancement). No source code or text is used. |

### F2 — Lock-safe migration rules: concurrent index builds, NOT VALID constraints, a lock timeout

| Field | Content |
|---|---|
| What is useful | A written and machine-checked rule set for migrations that run while the previous release serves traffic: indexes on existing tables are built concurrently outside a DDL transaction; a constraint added unvalidated is validated in a following step and tracked until it is; a lock wait is bounded. |
| Where in the source | `getlago/lago-api` `AGENTS.md:165-177` (migration rules: `algorithm: :concurrently` with `disable_ddl_transaction!` and no other schema object in the same migration; `if_not_exists: true`; a check for an invalid leftover index before a concurrent build; a `NOT VALID` constraint is validated by a second migration or registered with a `validate_by` deadline). `dev/cops/migrations_concurrent_index_cop.rb:1-39` and `dev/cops/migrations_if_not_exists_cop.rb:1-25` (the rules as lint). `spec/db/not_valid_constraints_spec.rb:1-60` with `db/not_valid_constraints.yml` (a test that reads the schema dump and fails on an unregistered `NOT VALID` constraint). `config/database.yml:3-7` (`statement_timeout`, `idle_in_transaction_session_timeout`, `lock_timeout` set per connection from environment variables). `app/models/concerns/sequenced.rb:35` (`SET LOCAL lock_timeout = '10s'` before an advisory lock). URLs: https://github.com/getlago/lago-api/blob/753abde3787f0931b4bf39df83b6a74960fe21a6/AGENTS.md ; .../dev/cops/migrations_concurrent_index_cop.rb ; .../config/database.yml |
| Why | Eulen runs `alembic upgrade head` as `preDeployCommand` (`railway.json:7`) and `EULEN_BACKEND_ARCHITECTURE.md` §30.4 (line 2646) requires every migration to be backward-compatible with the previous application version, which therefore serves while the migration runs. In `eulen/data/migrations/versions/` the upgrade functions contain 20 statements that take a table lock on a table created by an earlier revision: 10 `create_index` (0015:62, 0016:61, 0021:98-99, 0027:76, 0033:61, 62, 68, 0034:270, 0034:277), 5 `create_unique_constraint` (0018:146, 0024:85, 0026:89, 0026:95, 0035:56), 5 `create_foreign_key` (0016:57, 0017:121, 0020:75, 0020:82, 0029:50). The token `postgresql_concurrently` occurs 0 times in `eulen/data/migrations/` and `tests/eulen/data/`; `lock_timeout` occurs 0 times under `eulen/` and `config/`. `eulen/data/migrations/env.py:192-232` runs all pending migrations in one transaction (`context.begin_transaction()` at `:205` and `:215`, one `commit` at `:224`); `tests/eulen/data/test_migrations.py` (lines 122-1017) asserts revision order, schema parity and data-migration behaviour and contains no assertion on lock behaviour. |
| How | Source mechanism, restated as facts about PostgreSQL: a plain index build or a unique-constraint build blocks writes to the table for its duration; adding a foreign key validates under a lock; `CREATE INDEX CONCURRENTLY` cannot run inside a transaction block (Alembic 1.19.1 provides `MigrationContext.autocommit_block`, checked by import); a `NOT VALID` constraint followed by `VALIDATE CONSTRAINT`, and a unique index built concurrently then attached with `USING INDEX`, avoid the long write lock; a DDL statement waiting for a lock queues every later statement on that table behind it. |
| Proof 1 — index build while writing | Synthetic `ledger_like` table (uuid key, two uuid columns, text, numeric, timestamptz), one writer connection inserting every 5 ms, PostgreSQL 16.15. `CREATE INDEX` against `CREATE INDEX CONCURRENTLY`, build time / maximum single-insert latency: 500,000 rows 0.33 s / 0.33 s against 0.45 s / 0.03 s; 2,000,000 rows 1.28 s / 1.28 s against 1.40 s / 0.07 s; 5,000,000 rows 4.68 s / 4.67 s against 4.91 s / 0.46 s. Insert latency p50 stayed 0.84-0.99 ms in all runs. |
| Proof 2 — constraints, 5,000,000 rows | `ADD FOREIGN KEY` (validating): 0.55 s total, 0.55 s maximum insert latency; `NOT VALID` then `VALIDATE CONSTRAINT`: 0.53 s total, 0.00 s maximum insert latency. `ADD CONSTRAINT UNIQUE`: 2.71 s total, 2.71 s maximum latency; `CREATE UNIQUE INDEX CONCURRENTLY` then `ADD CONSTRAINT ... USING INDEX`: 4.65 s total, 0.13 s maximum latency. |
| Proof 3 — lock queue | One connection held a read transaction open for 4.0 s on a 1,000-row table; a second ran `ALTER TABLE ... ADD COLUMN`; a third read the table every 10 ms. Without `lock_timeout`: the `ALTER` was applied after the reader released, and the third connection's maximum stall was 4.01 s. With `lock_timeout = '1s'` on the migration connection: the `ALTER` failed with `LockNotAvailableError` and the maximum stall was 1.00 s. |
| References | `EULEN_BACKEND_ARCHITECTURE.md` §30.4 (expand, migrate, contract); `OPERATIONS.md` (release procedure); `tests/eulen/data/test_migrations.py:162` (migrations applied to an empty database). |
| Exact target point | `tests/eulen/data/test_migrations.py` (new assertions over `eulen/data/migrations/versions/`); `eulen/data/migrations/env.py:192-232` (`run_migrations_offline`, `_run`, `_run_async_migrations`: where a connection-level lock timeout and non-transactional steps attach); `eulen/data/engine.py:161-168` (`create_async_engine` call: no `connect_args` server settings are passed, which is where a runtime `statement_timeout` / `idle_in_transaction_session_timeout` / `lock_timeout` would attach). |
| Adoption type | Native rewrite (enhancement). No source code or text is used. |

### F3 — Ignore a Stripe subscription event that is older than the state already applied

| Field | Content |
|---|---|
| What is useful | A newer-wins guard on an event consumer: a record whose source `updated_at` is less than or equal to the stored one is skipped, so a late older event cannot overwrite newer state. |
| Where in the source | `getlago/lago` `events-processor/cache/consumer.go:105-160` (`processRecord`: a delete is skipped when the cached id differs, `:107-120`; an update is skipped when `GetUpdatedAt(existing) >= GetUpdatedAt(&model)`, `:146-156`; `ConsumerConfig.GetUpdatedAt` at `:20`). Related: per-customer, per-scope serialisation of concurrent operations in `getlago/lago-api` `app/services/customers/lock_service.rb:1-50` and `app/services/base_lock_service.rb:1-48`, and optimistic `lock_version` on wallets (`db/migrate/20250512081332_add_lock_version_to_wallet_transactions.rb`). URL: https://github.com/getlago/lago/blob/9144b1b638f3c67d954f2f7b7e37f0f77c642443/events-processor/cache/consumer.go |
| Why | `EventProcessor.apply` (`eulen/billing/service.py:346-375`) passes the event's `created` only as the audit timestamp `at` (`:356`); `_subscription_changed` (`:601-658`) and `transition` (`eulen/accounts/subscriptions.py:295-390`) set `(tier, status)` without comparing against when the stored state was last set. The `Subscription` model (`eulen/accounts/subscriptions.py:184-222`) has no column holding an event time or version. The sweeper orders by the row's own `created_at` (`eulen/billing/jobs.py:156-168`), which is receipt time. The webhook dispatches one ARQ job per event (`eulen/billing/router.py:399-404`), the row lock is per event (`eulen/billing/jobs.py:99`), and `resolve` reads the subscription without a lock (`eulen/accounts/subscriptions.py:284`). `EULEN_BACKEND_ARCHITECTURE.md` §19.2 (line 2052-2054) and `eulen/billing/service.py:382-386` address duplicate delivery and event arrival order for one pair of event types; neither addresses two events of the same type. |
| How | Persist the Stripe event time (or the subscription object's own version) that produced the current `(tier, status)` and apply an event only if its time is later than the stored one. |
| Proof 1 — executed on Eulen's real webhook path | Real application and PostgreSQL; two signed `customer.subscription.updated` events for one student with envelope `created` values 595 s apart; the event with the later `created` was delivered first, the earlier one second, then `sweep_stripe_events` ran. Case A: later event `canceled`, earlier event `active` → final state `mach` / `active` (Stripe's latest state: canceled). Case B: later event `active`, earlier event `canceled` → final state `mach` / `paused` (Stripe's latest state: active). In case A the sweep reported 2 events processed. |
| References | `EULEN_BACKEND_ARCHITECTURE.md` §19.2 (Stripe decides, Eulen records), §19.5 (pause semantics), §32.58. |
| Exact target point | `eulen/billing/service.py:346-375` (`apply`), `:601-658` (`_subscription_changed`), `:660-723` (`_subscription_deleted`, `_invoice_paid`, `_invoice_failed`); `eulen/accounts/subscriptions.py:184-222` (columns) and `:295-390` (`transition`); a new migration in `eulen/data/migrations/versions/` after `0041_generation_outcomes_and_latency.py` (expand-only, §30.4). |
| Adoption type | Native rewrite (enhancement). No source code or text is used. |

No finding qualifies as "deep engineering".

---

## 2. Rejected

| ID | Item | Source location | Proof of rejection |
|---|---|---|---|
| R1 | Adopting Lago (API, workers, front end, events processor) as a self-hosted billing service as is | `getlago/lago` `docker-compose.yml`; `getlago/lago-api` (Ruby 4.0.6, Rails 8) | Conflicts with `[DECIDED]` `EULEN_BACKEND_ARCHITECTURE.md:2058` ("Stripe is the sole source of truth for money ... Eulen's own tables record entitlement state, never a parallel revenue figure"; `eulen/billing/models.py` docstring): Lago persists invoices, fees and amounts. The unmodified AGPL-3.0 licence is compatible only as a separately run service, and `License.premium?` withholds features in 106 files (wallet rules, alerts). Runtime: Ruby 4.0.6 and Rails against Eulen's Python 3.13; the stack was not run (no Docker daemon, Ruby 3.3.6). |
| R2 | Prepaid wallet "ongoing balance" and the x402 reservation counter as the credit-enforcement mechanism | `docs/architecture.md:332` (ongoing balance refreshed every 5 minutes by default); `lago-api` `app/services/x402/reservation_counter.rb:31-43` (non-atomic `incrby` then compare); `app/services/x402/gate_checks/check_service.rb:6, 150` (`DEGRADED_CALL_HEADROOM = 1_000`, admits when the counter store is down); `app/services/wallets/balance/refresh_ongoing_usage_service.rb:59, 67` (`to_f.fdiv`) | Conflicts with `[DECIDED]` §18.4 (atomic Redis script check-and-deduct), §18.5 (hold before work, at most 3 actions in flight), §18.3 (exact decimals, micro-credit rounding in Eulen's favour) and §18.1 (worst-case bound is exact). A 5-minute refresh and float division cannot satisfy those. |
| R3 | Wallet transaction consumption tracking (each outbound deduction linked to the inbound top-ups it consumed) | `lago-api` `app/models/wallet_transaction_consumption.rb`; `app/services/wallet_transactions/track_consumption_service.rb:1-80`; migration guide v1.45.0 (search summary) | `[DECIDED]` §18.7 (line 1872): a refund takes back a proportional share cumulatively and the balance may go below zero; the decided mechanics need no per-purchase attribution of spend. No Eulen path was found where the absence changes an outcome, and no measurement was produced. |
| R4 | Automatic threshold and recurring top-ups with decline back-off and burst reporting | `lago-api` `app/services/wallets/threshold_top_up_service.rb:1-90`; `wallets/create_interval_wallet_transactions_service.rb` | Conflicts with `[DECIDED]` §18.7 (line 1875): overage is "presented plainly at the moment of the block, never pre-sold or pushed proactively" (`EULEN_UX_BLUEPRINT.md` §10.5). |
| R5 | Wallet credit expiry (`wallets.expiration_at`, consumption ordered by priority then expiry); granted versus purchased credit classes | `lago-api` `app/models/wallet.rb:66, 71, 149`, `app/models/wallet_transaction.rb`, `app/services/wallets/terminate_service.rb` | Not decided in Eulen documents; §18.3 consequence 2 values a purchased credit when consumed and states no expiry. Introducing one is a product decision (`CLAUDE.md` §8.2); no measurement of value was produced. |
| R6 | Wallet and usage alerts with decreasing thresholds | `lago-api` `app/services/usage_monitoring/*` (14 files); `create_alert_service.rb:137, 147` (premium) | Equivalent already decided and present: `EULEN_BACKEND_ARCHITECTURE.md` §17.4 notification category "usage window (approaching or resetting — disclosed ahead of the block, never after)" `[DECIDED]`; text `eulen/retention/copy.py:120` (`USAGE_WINDOW_APPROACHING`); §18.8 obligations. Alert feature is premium in the source. |
| R7 | Charge models (standard, graduated, package, volume, percentage, custom, dynamic), billable-metric aggregations, event expressions | `lago-api` `app/services/charge_models/` (22 files), `billable_metrics/` (21), `events/calculate_expression_service.rb`; `events-processor` `lago-expression` dependency (`go.mod`) | `[DECIDED]` §18.3: a charge is the catalogued cost of the calls and vendor units consumed, divided by the fixed `CREDIT_USD = $0.001`; the price catalog (`eulen/accounts/pricing/catalog.toml`) is the only place a rate lives. |
| R8 | Entitlements with typed privileges and per-subscription overrides | `lago-api` `app/services/entitlement/` (13 files); getlago.com entitlements guide (search summary) | `[DECIDED]` §19.6 (line 2082): a seat is a full annual Mach or Escape subscription, "not a separate institutional-only tier: every entitlement in §18 applies exactly as it does to any other student on that tier". |
| R9 | Dunning campaigns, payment requests, payment-provider orchestration | `lago-api` `app/services/dunning_campaigns/`, `payment_requests/`, `payment_providers/` (64 files) | `[DECIDED]` §19.1 (Stripe sole processor) and §19.5 (line 2070): a lapsed card and an intentional downgrade produce the same pause; `eulen/billing/service.py:117-139` keeps `past_due` entitled while Stripe retries. |
| R10 | Invoices, credit notes, taxes, e-invoicing, accounting and CRM integrations | `lago-api` `app/services/invoices/` (69), `credit_notes/` (20), `integrations/` (114), `e_invoices/` | `[DECIDED]` §19.2 / `EULEN_BACKEND_ARCHITECTURE.md:2058`: money records live only in Stripe. |
| R11 | `pg_partman` monthly range partitioning of the events table with 14-month retention | `getlago/lago` `docs/database_partitioning.md:1-251`; `scripts/postgresql.conf:81, 86-88` | Two conflicts. (a) `[DECIDED]` §4.6 (line 321): "Data retention is indefinite, and there is no scheduled purge job anywhere in this backend." (b) Executed on PostgreSQL 16.15: a partitioned table with Eulen's `UNIQUE (reservation_id, step_key)` (`eulen/accounts/metering.py:596`) fails with `unique constraint on partitioned table must include all partitioning columns`; with `created_at` added the constraint is accepted and a second insert with the same `(reservation_id, step_key)` and a later `created_at` was accepted (2 rows), which removes the database guarantee §18.6 relies on ("a retried job never charges twice"). The source's own index `idx_unique_on_enriched_events` includes `timestamp` (`docs/database_partitioning.md:90-91`). |
| R12 | Kafka/Redpanda, ClickHouse and Debezium event pipeline: events processor, in-memory CDC cache, ingest connectors, Kafka Connect | `events-processor/` (78 files), `connectors/` (6), `extra/kafka-connect/` (11), `extra/debezium_config.json` | `[DECIDED]` §32.7 (ARQ jobs), §32.23 (Tinybird append-only sink), §27 dependency manifest. Go tests run: `utils` ok, `models` ok, `cache` ok (2.674 s), `config/kafka` ok; `processors/events_processor` build failed (missing native library `libexpression_go`); `config/database` failed (needs a reachable database role). Gain: none measured. |
| R13 | Dead-letter topic after a 12-hour retry window for failed events | `events-processor/processors/events_processor/processor.go:74-77`; `event_producer_service.go` `ProduceToDeadLetterQueue` | Equivalent present in Eulen: `eulen/billing/jobs.py:70-76` (`MAX_ATTEMPTS = 10`, row retained, `last_error` kept) and `eulen/billing/models.py:85-90`. |
| R14 | Inbound webhook state machine with a processing lease (`processing_at`, 2-hour window, retry job every 15 minutes) | `lago-api` `app/models/inbound_webhook.rb:1-30`; `clock.rb:235` | Eulen processes inside one transaction holding `SELECT ... FOR UPDATE` on the event row (`eulen/billing/jobs.py:88-110`); a crashed worker rolls back and leaves `processed_at` null, so no "processing" state can be stranded. |
| R15 | Outbound webhook signing: HMAC-SHA256 over the payload alone, or RS256 JWT | `lago-api` `app/models/webhook.rb:57-86` | Eulen's scheme signs a timestamp together with the body and refuses beyond 300 s (`eulen/analytics/signing.py:44, 52, 97`; `eulen/billing/admin.py:56-59, 123-158`); the source's HMAC has no timestamp (`webhook.rb:83-86`). |
| R16 | Redis `LOADING` retry middleware | `lago-api` `lib/lago/redis_loading_retry_middleware.rb:1-80` | Measured: with redis-py 5.3.1 defaults against Redis 7.0.15 loading a 225,774,713-byte RDB (6,000,000 keys), 52 consecutive `BusyLoadingError` over 5.5 s before the first success, no client-side retry. The size of Eulen's Redis dataset and the length of its load window were not measured (`OPERATIONS.md:977` sets `maxmemory` 1500mb); gain for Eulen not demonstrated. |
| R17 | Docker image boot-contract script and single-image CI check | `lago-api` `ci/docker-boot-contract.sh:1-260`; `getlago/lago` `.github/actions/test-single-image/action.yml`, `.github/workflows/docker-ci.yml` | Eulen's deployment is Nixpacks (`railway.json:4`), not an image with a configurable entrypoint. Process roles are tested (`tests/eulen/test_worker.py`, `tests/eulen/test_scheduler.py` read `Procfile`), and the empty-database migration path is tested (`tests/eulen/data/test_migrations.py:162`). |
| R18 | Data changes as separate backfill jobs instead of inside migrations | `lago-api` `app/jobs/database_migrations/` (60+ jobs) | Eulen has data statements in migrations 0024, 0026, 0027, 0028, 0029, 0031, 0032 (counted by the migration scan) and `EULEN_BACKEND_ARCHITECTURE.md:2652` (§30.4) records that no release of the application had been deployed when 0039 landed. No table-size measurement of those statements was produced. |
| R19 | Lint forbidding `drop_column` and `drop_table` | `lago-api` `dev/cops/no_drop_column_or_table_cop.rb`; `docs/dropping_columns_and_tables.md` | `eulen/data/migrations/versions/0039_drop_council_takes_generation_id.py` is a same-release contract step by founder decision (`EULEN_BACKEND_ARCHITECTURE.md` §30.4, 2026-10-17); a blanket ban contradicts it. |
| R20 | Configurable session `statement_timeout` and `idle_in_transaction_session_timeout` on every connection | `lago-api` `config/database.yml:3-7` | `lock_timeout` is carried into F2 with measurement. For the other two no Eulen path with a measured unbounded wait was produced; gain not demonstrated. |
| R21 | `synchronous_commit = off` and `wal_level = logical` server profile | `getlago/lago` `scripts/postgresql.conf:44, 47` | Conflicts with `[DECIDED]` §19.2 ordering (verify, persist synchronously, then `200`): with asynchronous commit a committed `stripe_events` row or `ledger_lines` row can be lost after a crash although Stripe was acknowledged. |
| R22 | Lago's AI assistant (`ai_conversations`, MCP client over a Mistral agent) | `lago-api` `app/services/ai_conversations/stream_service.rb:1-80`, `lib/lago_mcp_client/` | `[DECIDED]` §9.1 (DeepInfra serving DeepSeek-V4-Flash-0731). `stream_service.rb:67-73` sends the raw exception message to the client; `EULEN_BACKEND_ARCHITECTURE.md:2492` forbids disclosing internals. |
| R23 | Per-vendor throttling registry | `lago-api` `config/initializers/throttling.rb:1-60` | Equivalent present and broader: §32.73 (outbound vendor pacing), `eulen/knowledge/external/pacing.py`. |
| R24 | x402 agent payments (on-chain settlement, Coinbase CDP facilitator) | `lago-api` `app/services/x402/` (25 files) | `[DECIDED]` §19.1: Stripe is the sole payment processor. |
| R25 | `transaction_id` idempotency, batch-atomic ingestion, idempotency-key records | `lago-api` `app/services/events/create_service.rb:48`, `idempotency_records/key_service.rb`, `validate_creation_service.rb` | Equivalent present: `ledger_lines (reservation_id, step_key)` unique (`eulen/accounts/metering.py:596`), `stripe_events.stripe_event_id` primary key (`eulen/billing/models.py:59`), `overage_purchases.stripe_checkout_session_id` unique (`:109`), `Idempotency-Key` pass-through (`eulen/billing/router.py:144`). |
| R26 | Per-customer advisory-lock service | `lago-api` `app/services/base_lock_service.rb`, `customers/lock_service.rb` | Eulen serialises settlement with row locks on `credit_ledger` and Redis scripts (§18.6); the `lock_timeout` part is in F2; no measured contention case was produced. |
| R27 | Private-address blocking for customer-configured webhook endpoints | `lago-api` `lib/lago_http_client/`, `webhooks/send_http_service.rb:47-55` | Eulen has no customer-configured outbound endpoint; its fetched URLs pass `eulen/knowledge/external/guard.py` (§21.4). |
| R28 | `Lago::Diagnostics` masked support report | `lago-api` `lib/lago/diagnostics.rb:1-80` | Eulen is operated by its owners; readiness and runbook exist (`eulen/observability/health.py`, `OPERATIONS.md`); no gap measured. |
| R29 | README capability and customer claims (SOC 2 Type II, "$829 million" monthly invoices, "under 5 ms p99" SDK overhead, named customers) | `getlago/lago` `README.md` | Claims without code or executed output in the source set; excluded by the proof standard. The SDK and MCP repositories named there are not part of the sources. |
| R30 | getlago.com pages (pricing, entitlements, ingestion guide, Mistral template and customer story, wallet and alert docs, changelog) | https://getlago.com/ and subdomains | Unreachable (see header); search summaries state nothing beyond the repository content already examined (ledger 3.4). The Premium feature list was not retrievable. |
| R31 | `getlago/lago-front` (React/TypeScript, GraphQL client, design system) and its `.agents/` skills | `lago-front` (3,435 files) | Eulen is a backend repository; no code path or product surface in this repository consumes it. Licence ambiguity (AGPL `LICENSE`, MIT `package.json`). |
| R32 | Outbound-body sanitiser (`scrub` and 64 KB truncation before storing a remote response) | `lago-api` `app/services/webhooks/send_http_service.rb:89-93` | Eulen stores no remote response body in a database column: `last_error` values are `type: message` of local exceptions or fixed strings (`eulen/billing/jobs.py:119`, `eulen/analytics/sender.py:265, 285`). |
| R33 | Idea: derive in-flight inference cost from streamed token counts (Lago AI demo: input and output token events priced at fixed per-token amounts) | `getlago/lago` `examples/agentic-ai-demo/seed-and-verify.sh`; README "See Lago price an AI workload" | The example prices rounded cents through a Lago plan; Eulen prices exact decimals from provider receipts (§18.3, §18.6). No capability beyond Eulen's ledger. |

---

## 3. Coverage ledger

### 3.1 Methods

| Method | Description |
|---|---|
| M1 | Checkout at the pinned revision and tracked-file inventory by directory (`git ls-files`, counts below). |
| M2 | Read: the stated lines or whole file were read. |
| M3 | Keyword sweep: `git grep -I` with extended patterns over all tracked files of the repository named (counts in 3.3). |
| M4 | Path and name classification only (file not opened). Always paired with M3 for the repository, never alone for logic. |
| M5 | Execution against Eulen: the real application under pytest with PostgreSQL 16.15 and Redis 7.0.15; temporary test modules were deleted afterwards (`git status` clean before the commit). |
| M6 | Execution with synthetic PostgreSQL tables and a real Redis (asyncpg 0.31.0, redis-py 5.3.1). |
| M7 | Source tests (`go test -C`, go1.25.0 toolchain). |
| M8 | Web-search result summaries for getlago.com (site not fetchable). |
| M9 | Eulen-side reading of the files named in 3.5 and in the findings. |

### 3.2 Executed runs

| Run | Result |
|---|---|
| NUL byte through seven client-string call sites (M5) | Section 1, F1 Proof 1. Control calls 200/201; six NUL calls raised `DBAPIError` / `CharacterNotInRepertoireError`; the thread-title call returned 200 (`xy`). |
| OpenAPI extraction of string-typed request fields (M5) | 121 operations; 33 with a free-form string in the body or query. |
| Migration scan (M9, AST over `upgrade()` of the 41 revisions) | 106 `create_index` calls; 10 on tables created by an earlier revision; 5 `create_unique_constraint` and 5 `create_foreign_key` on earlier tables; `postgresql_concurrently`: 0. |
| Index build while writing, 3 sizes (M6) | F2 Proof 1. |
| Constraint additions, 5,000,000 rows (M6) | F2 Proof 2. |
| Lock queue behind a read transaction (M6) | F2 Proof 3. |
| Partitioned unique constraint (M6) | R11. |
| Redis loading (M6) | R16: dataset of 6,000,000 keys populated with `DEBUG POPULATE`, saved (225,774,713 bytes), server restarted, client polled every 20 ms: 52 `BusyLoadingError`, first success at 5.507 s. |
| Out-of-order Stripe events (M5) | F3 Proof 1, both cases. |
| Event retry exhaustion (M5) | 12 sweeps against one event whose handler always raised: `attempts` 1..10 then 10, 10; log records on sweeps 1-10, none on 11 and 12. (Observation about Eulen; reported in chat, not a finding.) |
| Timezone preference (M5) | `Not/AZone` → 422; `Asia/Amman` → 200. |
| Go tests, `events-processor` (M7) | `utils` ok, `models` ok, `cache` ok, `config/kafka` ok; `processors/events_processor` build failed (link: `-lexpression_go`); `config/database` failed (role `root` absent); `processors` has no test files. |

### 3.3 Keyword sweeps (M3)

Patterns are extended regular expressions; `getlago/lago-api` counts exclude `spec/`, `db/structure.sql`, `schema.graphql`, `schema.json`. The DB-lock-safety row used `lock_timeout|statement_timeout|idle_in_transaction|NOT VALID|validate_foreign_key|validate_check_constraint|algorithm: :concurrently|disable_ddl_transaction` for `lago-api` and `lock_timeout|statement_timeout|idle_in_transaction|NOT VALID|CONCURRENTLY|concurrently` for the other two repositories. The NUL / encoding row used `null.?byte|\\u0000|\.scrub|valid_encoding|unicode_normalize`.

| Topic | `lago` (167) | `lago-api` (7,247) | `lago-front` (3,435) | Disposition |
|---|---|---|---|---|
| NUL / encoding (`null byte`, `\u0000`, `scrub`, `valid_encoding`, `unicode_normalize`) | 0 | 9 | 0 | hits inspected with line context: `customer.rb`, `customer_metadata.rb`, `invoice_metadata.rb` (F1), `users_service.rb:16`, `x402/settlements/verify_service.rb:75` (F1), `webhooks/send_http_service.rb:92` (R32), `x402/chain/rpc_client.rb:50`, `lib/lago/diagnostics.rb:92, 104, 728` (R28) |
| DB lock safety (`lock_timeout`, `statement_timeout`, `idle_in_transaction`, `NOT VALID`, `CONCURRENTLY`/`algorithm: :concurrently`, `validate_*_constraint`, `disable_ddl_transaction`) | 0 | 367 (mostly migrations) | 1 | F2, R20 |
| Idempotency (`idempoten`, `transaction_id`) | 9 | 133 | 6 | R25 |
| Retry / backoff | 10 | 81 | 56 | R13, R14 |
| Advisory / row locks (`advisory_lock`, `with_lock`, `lock!`, `FOR UPDATE`) | — | 36 | — | R26 |
| Partitioning (`pg_partman`, `PARTITION BY`, `partition`) | 2 | 33 | 0 | R11 |
| Throttle / rate limit | — | 66 | — | R23 |
| Reservation / pre-authorisation | — | 8 | — | R2 |
| Wallet / credit balance (`ongoing_balance`, `wallet_transaction`, `prepaid`) | — | 205 | — | R2-R5 |
| Alerts / thresholds | — | 176 | — | R6 |
| Webhook signing | — | 12 | — | R15 |
| Dead letter | 8 | 9 | 1 | R13 |
| Out-of-order / `updated_at` / `lock_version` | 21 | `lock_version`, `stale object`: 6 | 83 | F3 |
| Redis resilience (`LOADING`, `Sentinel`) | 4 | 5 | 34 | R16 |
| Private-address blocking | — | 6 | — | R27 |
| LLM / assistant | — | 13 | — | R22 |
| Decimal / money (`BigDecimal`, `fdiv`, `to_f`) | — | 160 | — | R2 |

### 3.4 Unverified

| Item | State |
|---|---|
| Any content of getlago.com and its documentation subdomains | Not fetched. Facts attributed to the site (pricing tiers, entitlements model, batch limit of 100 events, wallet balance semantics, April 2026 wallet traceability entry, v1.45.0 migration guide, Mistral story) come from web-search summaries only. |
| Behaviour of a running Lago (API, wallets, alerts, events) | Not run. |
| F1: HTTP status in a served process | The test client re-raises application exceptions; the status a deployed ASGI server returns was not observed. |
| F1: NUL behaviour on PostgreSQL 18 | Executed on 16.15 only. |
| F1: operations not reached | `POST /v1/documents`, `POST /v1/card-sets`, `POST /v1/study-groups` and the 26 other string-bearing operations were not probed; JSON object values (JSONB columns) were not probed. |
| F2: lock effects on Eulen's tables | Measured on synthetic tables; Eulen's launch row counts were not measured. Results on PostgreSQL 18 were not measured. |
| F3: Stripe's documented ordering guarantee | `docs.stripe.com` unreachable (403 on `CONNECT`); the finding rests on the executed outcome for a reordered pair and on the traced absence of a guard. Two workers applying two events for one account at the same moment was traced (`router.py:399-404`, `jobs.py:99`, `subscriptions.py:284`), not executed. |
| R16: Eulen's Redis load window | Not measured. |
| R18, R20: effect on Eulen | No measurement. |
| `getlago/lago-front` internals | Classified by path and keyword sweep only. |

### 3.5 Units

#### 3.5.1 `getlago/lago` at `9144b1b` (167 files)

| Unit | Files | Classification | Method |
|---|---|---|---|
| `README.md` | 1 | product description; claims (R29) | M2 full |
| `LICENSE`, `CODE_OF_CONDUCT.md`, `PULL_REQUEST_TEMPLATE.md` | 3 | licence / boilerplate | M2 (LICENSE head), M4 |
| `CONTRIBUTING.md`, `docs/dev_environment.md`, `deploy/README.md`, `docker/README.md`, `connectors/README.md` | 5 | process / deployment docs | M2 (headings), M3 |
| `docs/architecture.md` | 1 | architecture (queues, clock, Redis, signing) | M2 full |
| `docs/monitoring.md` | 1 | Sidekiq Prometheus metrics and alerts | M2 full |
| `docs/database_partitioning.md` | 1 | R11 | M2 full |
| `docs/images/` | 10 | images | M4 |
| `docs/arch_diagram.png` | 1 | image | M4 |
| `events-processor/main.go`, `processors/main_processor.go`, `processors/events_processor/{processor,enrichment_service,event_producer_service,subscription_refresh_service}.go` | 6 | event pipeline | M2 full |
| `events-processor/config/kafka/consumer.go`, `utils/result.go`, `models/{event,stores,query_streaming}.go`, `cache/{cache,consumer}.go`, `README.md` | 9 | consumer, result type, flag store, cache | M2 full |
| `events-processor` remaining Go sources (`cache/*`, `models/*`, `config/*`, `utils/*`, tracing) and `*_test.go`, `tests/*` mocks, `go.mod`, `go.sum` | about 66 | supporting code and tests | M3, M4, M7 (runs listed) |
| `connectors/http.yml`; `connectors/{sqs,kinesis}.yml`, `main.go`, `Dockerfile` | 5 | ingest connectors | M2 (`http.yml` full), M4 |
| `examples/agentic-ai-demo/{seed-and-verify.sh,run.sh}` and compose file | 3 | demo | M2 (`seed-and-verify.sh` full), M4 |
| `docker-compose.yml`, `docker-compose.dev.yml`, `deploy/*` (7), `docker/*` (6) | 16 | deployment | M2 (`docker/redis.conf` effective lines), M3, M4 |
| `scripts/postgresql.conf`, `scripts/pg-init-scripts/*` | 2 | server profile (R21) | M2 (`postgresql.conf` effective lines), M4 |
| `extra/*` (nginx, ssl, redis, clickhouse, debezium_config.json) | 10 | infrastructure config | M3, M4 |
| `extra/kafka-connect/clickhouse-kafka-connect-v1.3.4/` (docs, lib, assets) | 4 | vendored third-party connector, binary jar | M4 |
| `.github/actions/test-single-image/action.yml`, `.github/workflows/docker-ci.yml` | 2 | CI | M2 full |
| other `.github/workflows/*` (9), `.github/ISSUE_TEMPLATE/*` | 11 | release / build CI | M3, M4 |
| `traefik/*`, `.env.development.default`, `.gitmodules`, `.gitignore`, `.dockerignore`, `api`, `front` | about 8 | configuration and submodule pointers | M2 (`.gitmodules`), M4 |

#### 3.5.2 `getlago/lago-api` at `753abde` (7,247 files)

| Unit | Files | Classification | Method |
|---|---|---|---|
| `app/services` | 1,073 | domain logic: integrations 114, webhooks 81, invoices 69, payment_providers 64, subscriptions 46, events 44, fees 31, x402 25, charges 24, charge_models 22, billable_metrics 21, credit_notes 20, wallets 19, customers 19, usage_monitoring 14, entitlement 13, wallet_transactions 9, and about 60 smaller directories | M3 over all; M2 of: `base_lock_service.rb`, `idempotency_records/*`, `events/{create_service,validate_creation_service,post_validation_service}.rb`, `wallet_transactions/{track_consumption_service,recredit_service}.rb`, `wallets/threshold_top_up_service.rb`, `wallets/balance/refresh_ongoing_usage_service.rb`, `x402/{reservation_counter,refresh_claim}.rb`, `x402/gate_checks/check_service.rb`, `webhooks/{send_http_service,retry_service}.rb`, `customers/lock_service.rb`, `ai_conversations/stream_service.rb` (1-80), `validators/decimal_amount_service.rb` |
| `app/models` | 245 (+ concerns 20) | persistence | M3; M2 of `concerns/null_byte_sanitizable.rb`, `concerns/sequenced.rb:25-45`, `inbound_webhook.rb`, `wallet_transaction_consumption.rb`, `webhook.rb:57-100`; concern names listed |
| `app/jobs` | 271 | async jobs | M3; `database_migrations/` listed (60+), `send_http_webhook_job.rb`, `concerns/concurrency_throttlable.rb` read |
| `app/graphql`, `schema.graphql`, `schema.json` | 965 + 2 | GraphQL adapter for the UI | M3 (patterns), M4 |
| `app/controllers`, `app/serializers`, `app/views`, `app/contracts`, `app/mailers`, `app/queries`, `app/validators`, `app/support`, `app/consumers`, `app/channels` | 119, 156, 76, 12, 11, 60, 9, 6, 3, 3 | REST adapter, serialisation, query objects | M3; M2 of `app/validators/timezone_validator.rb`, `app/queries/cursor_pagination/total_count.rb` (1-60) |
| `db/migrate` (736), `db/views` (78), `db/clickhouse_migrate` (49), `db/seeds` (12), `db/structure.sql` | 878 | schema history | M3; `20250512081332_add_lock_version_to_wallet_transactions.rb` read |
| `lib/` (`lago`, `lago_utils`, `lago_http_client`, `lago_mcp_client`, `lago_eu_vat`, `tasks`, `generators`, `active_job`) | 90 | libraries and rake tasks | M3; M2 of `lib/lago/redis_loading_retry_middleware.rb`, `lib/lago/diagnostics.rb` (1-80), `lib/migrations/extension_helper.rb` |
| `config/` (initializers 26, locales 84, sidekiq 13, environments, routes) | 142 | configuration | M3; M2 of `database.yml` (1-60), `initializers/{license,throttling}.rb` |
| `dev/cops` (9) | 9 | custom lint rules | M2 full: `migrations_concurrent_index_cop.rb`, `migrations_if_not_exists_cop.rb`, `no_drop_column_or_table_cop.rb`; M4 for the other six |
| `docs/` (2), `ci/` (2), `scripts/` (23), `benchmarks/` (1) | 28 | docs and scripts | M2 full: `docs/dropping_columns_and_tables.md`, `ci/docker-boot-contract.sh`; `benchmarks/device_info_benchmark.rb` read; scripts M4 |
| `AGENTS.md`, `CLAUDE.md`, `README.md`, `CONTRIBUTING.md`, `Gemfile`, `Gemfile.lock`, `.ruby-version`, `.tool-versions`, `LICENSE` | 9 | repository meta | M2 (`AGENTS.md:91-200`, `.ruby-version`, `.tool-versions`, `Gemfile` 1-40), M4 |
| `spec/` (services 959, graphql 698, jobs 204, models 199, factories 156, serializers 136, scenarios 136, fixtures 135, requests 91, views 80, support 71, queries 56, lib 53, mailers 15, db 11, other) | 3,033 | tests | M3 excluded from sweeps by design; M2 of `spec/db/not_valid_constraints_spec.rb` (1-12); M4 |
| remaining root files (`Dockerfile*`, `.rubocop.yml`, `renovate.json`, `karafka.rb`, `clock.rb`, `Rakefile`, `public/`, `tmp/`, `storage/`, `vendor/`, `log/`, `bin/`, `.github/`) | about 60 | build and runtime | M3; `clock.rb:189, 235` read |

#### 3.5.3 `getlago/lago-front` at `9491142` (3,435 files)

| Unit | Files | Classification | Method |
|---|---|---|---|
| `src/components` | 1,628 | UI components | M3, M4 |
| `src/pages` | 922 | UI pages | M3, M4 |
| `src/core`, `src/hooks`, `src/formValidation`, `src/layouts`, `src/contexts`, `src/styles`, `src/lib`, `src/public`, `src/generated` | about 480 | client logic | M3, M4 |
| `packages/design-system`, `packages/configs` | 209 | UI library | M3, M4 |
| `.agents/skills`, `.agents/docs`, `.agents/hooks` | 53 | agent skills and conventions for the front end | M2 (`cve-doctor/SKILL.md` 1-60), M4 |
| `cypress`, `translations`, `scripts`, `.github`, root config | about 140 | tests, i18n, tooling | M4 |

#### 3.5.4 getlago.com

| Unit | Classification | Method |
|---|---|---|
| Pricing page; open-source versus Premium split | commercial | M8, unverified |
| Entitlements guide and product page | product | M8, unverified |
| Ingesting usage guide; events batch API reference | product | M8, unverified |
| Wallets overview, credits consumption alerts, credit ledgers report, wallet API | product | M8, unverified |
| Mistral per-token template and customer story | marketing | M8, unverified |
| Product changelog (wallet traceability); migration guide v1.45.0 | product | M8, unverified |
| Remaining site (blog, customers, security, platform pages, `llms.txt`, API reference, documentation index) | marketing and documentation | not examined (unreachable) |

#### 3.5.5 Eulen units examined (targets and comparisons)

| Unit | Method |
|---|---|
| `EULEN_BACKEND_ARCHITECTURE.md` §4.6, §9.1, §17.4, §18.1-§18.11, §19.1-§19.6, §20 (partial), §25.2-§25.5, §26.3, §30.4, §32.7, §32.23, §32.73, §33 | M9 read |
| `eulen/billing/{service,models,jobs,router,admin,stripe_gateway,catalogue}.py` | M9 full read |
| `eulen/accounts/subscriptions.py:184-390`, `eulen/accounts/metering.py:560-620`, `eulen/accounts/schemas.py:1-75, 147-161`, `eulen/chat/schemas.py` (request types), `eulen/chat/titles.py:100-130`, `eulen/analytics/{sender,signing}.py` (partial), `eulen/observability/health.py:1-80`, `eulen/data/{redis,engine}.py`, `eulen/data/migrations/env.py:186-235` | M9 read |
| `eulen/data/migrations/versions/0001`-`0041` | M9 AST scan of `upgrade()` |
| `tests/conftest.py`, `tests/eulen/chat/conftest.py`, `tests/eulen/chat/test_routes.py` (1-120), `tests/eulen/billing/{test_webhook,test_billing_failures}.py`, `tests/eulen/data/test_migrations.py` (test names) | M9 read; M5 reuse of fixtures |
| `.github/workflows/ci.yml` (jobs `audit`, `build`, service images), `railway.json`, `Procfile` | M9 read |
| `OPERATIONS.md` (Redis section, 860-990) | M9 read |
