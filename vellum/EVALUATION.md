# Vellum — source evaluation against eulen-backend

## 0. Scope, base and environment

| Item | Value |
|---|---|
| Source 1 | https://github.com/vellum-ai/vellum-assistant — shallow clone (depth 1), commit `8e0a4fd7fcfcd7c22fef9d579e733dc5c4cabec9` (2026-10-12T18:27:56-05:00). Licence MIT (`LICENSE`, "Copyright (c) 2025 Vellum AI"). 14,363 tracked files: 9,376 non-test files (1,835,225 lines) and 4,987 test files (1,671,437 lines). No Git LFS pointers present. |
| Source 2 | https://www.vellum.ai/ — not reachable from the execution environment: the egress proxy answered 403 to CONNECT for `www.vellum.ai`, `vellum.ai` and `docs.vellum.ai`; WebFetch returned ENOTFOUND. The `/docs` section's source is `clients/docs` in Source 1 (`clients/docs/README.md`: "serving https://www.vellum.ai/docs"). The marketing root has no source in Source 1. |
| Project base | `aimware-ai/eulen-backend` `origin/main` = `6e97525fdd88f49730d69082d7fad23a363eec60` |
| Runtime | Python 3.13.16 (`requires-python >=3.13,<3.14`); dependencies installed with `uv sync --frozen --all-groups` from `uv.lock` |
| Services | PostgreSQL 16 with pgvector 0.8.1 built from tag `v0.8.1` (CI image: `pgvector/pgvector:pg18` — version delta), Redis (local) |
| Baseline | `python -m tools.retrieval_eval --tier 1` exit 0; all 8 memory cells equal `eval/launch/memory_parameters.json` `production.cells`. `ruff check .` and `ruff format --check .` pass (750 files formatted). Full pytest result: see §0.1. |
| Governing items checked | `CLAUDE.md` §1, §8.2, §8.8, §8.9; `EULEN_BACKEND_ARCHITECTURE.md` [DECIDED] items and §33 register |

### 0.1 Full test suite on the base

`pytest tests -q -p no:cacheprovider` on detached `origin/main` (`6e97525`), `DATABASE_URL` and `REDIS_URL` set to the local services: 46 failed, 6,953 passed, 67 skipped, 70 warnings, 2,259 s.

| Failures | Count | Files | Observed cause |
|---|---|---|---|
| Document ingestion, `httpx.ProxyError: 403 Forbidden` raised under `huggingface_hub.snapshot_download` inside `docling` | 14 | `tests/eulen/chat/test_ingestion.py`, `tests/eulen/knowledge/ingestion/*`, `tests/eulen/workspace/test_library_ingestion.py` | `https://huggingface.co` returns no response through the session egress proxy (`curl` status `000`) |
| Document ingestion, captured log "could not be read" / "could not be parsed" / `error_reason='parse_failed'`, no proxy traceback in the failure section | 30 | same files | Same parse path; not separately reproduced with network access — UNVERIFIED |
| PDF export, no font name containing "Arabic" or "Naskh" among embedded fonts (embedded: Inter, DejaVu Sans) | 2 | `tests/eulen/workspace/export/test_pdf.py` | `fc-list` in the session lists no font whose name contains "naskh" or "arabic" |

An earlier run with `--maxfail=30` stopped at 56% with 4,235 passed, 37 skipped, 30 failed, all within the first row's files.

### 0.2 Method codes

| Code | Meaning |
|---|---|
| INV | Scripted inventory row (path, line count, extracted leading comment, test/source flag) for every one of the 14,363 files |
| SWEEP | 21-signal regular-expression sweep over the 8,300 non-test text sources (`.ts .tsx .js .mjs .py .swift .kt .java .sh .md .yaml .yml`); the 8–12 highest-hit files per signal were opened and triaged |
| NAMES | File-name list of the unit viewed |
| HDRV | Leading comments of the unit's files viewed (all files, or the stated sample) |
| R(file) / R(file a-b) | File read in full / lines a–b read |
| RUN | Executed against the project (output recorded in §1 or §2) |
| UNVERIFIED | Not examined, or not reachable; any statement about it is not evidence |

---

## 1. Findings

Six findings. Adoption type is stated per finding; package adoptions as is: `babel` in F5 (already locked) and `vulture` in F6.

### F1 — Per-turn memory selection is emitted ahead of the conversation history, so the history is uncached whenever the student holds memory

- **Source and location.** Vellum attaches each turn's memory selection to that turn's own user message, persists the rendered block in the message metadata, and never rewrites it; earlier messages stay byte-identical and ride the provider's cached prefix. Only sections not already resident are added; re-selected resident sections appear as path-only pointers on the new tail.
  - `assistant/src/plugins/defaults/memory/v3/injector.ts:1-77` ("frozen net-new sections + per-turn pointer"; "The block is FROZEN thereafter: prior turns' blocks stay byte-identical in history, ride the provider's cached prefix")
  - `assistant/docs/architecture/memory.md:185-199` ("Frozen section blocks stay on historical user messages so the provider prefix stays cacheable")
  - `assistant/src/plugins/defaults/memory/tail-reinjection-strip.ts:1-50`
  - Blob links: https://github.com/vellum-ai/vellum-assistant/blob/8e0a4fd7fcfcd7c22fef9d579e733dc5c4cabec9/assistant/src/plugins/defaults/memory/v3/injector.ts and https://github.com/vellum-ai/vellum-assistant/blob/8e0a4fd7fcfcd7c22fef9d579e733dc5c4cabec9/assistant/docs/architecture/memory.md
- **Why it is useful.** Eulen emits the student snapshot (profile lines and ranked memories) between the system prompt and the history (`eulen/inference/context.py:570-578`) and documents it as stable across a student's turns (`eulen/inference/context.py:565`; `EULEN_BACKEND_ARCHITECTURE.md:563`, row "B1 — Student snapshot": "Stable across a student's turns"). Its memory lines are the output of a per-message ranking sorted by score then id (`eulen/memory/service.py:527-582`; `eulen/chat/turn.py:483-510`). The provider reuses a prefix only up to the first changed byte, in whole 1,024-token blocks (`EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 4). A changed snapshot therefore makes every message behind it uncached input. Eulen measured the same mechanism on the live route for retrieved passages: cached share 5.94% → 44.9% and input cost −30.6% when per-turn content moved behind the history (`eval/economics/cache_layout.json`; `EULEN_BACKEND_ARCHITECTURE.md` §8.2.1). Cached input costs $0.015/M against $0.06/M uncached (`eval/thinking/route_contract.json` `model_metadata.pricing`).
- **How.** Idea only, written natively. Two placements were simulated: (B) the snapshot emitted after the history, immediately before the question (the position `assemble` already gives passages, `eulen/inference/context.py:577`); (C) each turn's memory block carried as a user-role message beside that turn's question and kept in the history as the text first sent (Vellum's mechanism without its net-new de-duplication). B needs no new storage; C needs the rendered block stored per user message.
- **Proof (executed).**
  1. *Byte stability of the snapshot.* The product's own `service.add`/`service.retrieve` (production weights, `MEMORY_TOP_K` 20, `STANDING_LIMIT` 6, committed Qwen3-Embedding-0.6B vectors) and `context.region_b` were run over the memory gold set (`eval/memory/v1`: 16 students, stores of 30 and 200 facts, each student's first 10 monolingual queries as consecutive turns; 144 consecutive pairs per store size). Region B was byte-identical between consecutive turns in 0 of 144 pairs at both sizes; the selected fact set was identical in 4 of 144 pairs at 30 facts and 0 of 144 at 200 facts; mean shared leading text was 73.2 tokens of a mean region B of 362.0 (30 facts) and 369.7 (200 facts) tokens. The gold queries are independently authored per student, not follow-up questions.
  2. *Prefix reuse.* The same 144 pairs per size were assembled with `context.assemble` (budget 256,000; history = previous questions plus a fixed 800-token filler answer per turn; region A is 587 tokens in English, 594 in Arabic) and the common token prefix of consecutive requests was cut to whole 1,024-token blocks. Without profile or skill catalog: layout A (current) cached 0 of 715,503 prompt tokens (30 facts) and 0 of 716,606 (200 facts); mean common prefix 663.7 tokens. Layout B cached 466,944 tokens (65.26% / 65.16%), input cost $0.042930 → $0.021918 (−48.95%) at 30 facts and $0.042996 → $0.021984 (−48.87%) at 200 facts. Layout C cached 743,424 of 979,913 (75.87%) and 750,592 of 987,319 (76.02%), input cost −40.97% / −40.78%. With a profile (name, role, major and university) and a skill-catalog message of about 900 tokens: layout A cached 17.45% / 17.42%, layout B 70.75% / 70.66% (−46.00% / −45.93%), layout C −41.96% / −41.22%.
  3. *Share of cost.* On the 652 completed turns of depth ≥ 2 in `eval/thinking/runs/*.jsonl`, input tokens cost $0.1015 uncached plus $0.0060 cached against $0.4890 of output: input is 18.0% of the generation call's cost.
  4. *The harness never populated memory.* `tools/thinking_effort.py` references memory only through `memory_lexing` (lines 78, 587); no `user_memories` row is written. The A/B behind §8.2.1 therefore ran with a profile-only snapshot, the stable case.
- **References.** `EULEN_BACKEND_ARCHITECTURE.md` §8.2, §8.2.1, §32.29, §33.1 item 4; `eval/economics/cache_layout.json`; `eval/memory/v1/`; `eval/launch/memory_parameters.json` (`production.k` 20, `standing_limit` 6); `tests/eulen/inference/test_context.py:232-237` (same inputs give the same bytes; a changed memory changes the bytes) and `:345` (emission-order test).
- **Target points.** `eulen/inference/context.py:570-578` (emission order); `eulen/inference/context.py:353` (`region_b`), `:466` (`assemble`); `eulen/chat/turn.py:483-510` (`memories`), `:663`, `:675`, `:871` (selection feeding `assemble`); `eulen/memory/service.py:578-582` (ordering); `EULEN_BACKEND_ARCHITECTURE.md:563` (B1 row). Placement C additionally touches `eulen/chat/models.py` (`Message`) and a new migration under `eulen/data/migrations/versions/`.
- **Adoption type.** Native (idea). Placement B: enhancement. Placement C: enhancement with schema addition. `[DECIDED]` conflict check: §32.29 is `[ARCHITECTURE]`, not `[DECIDED]`; no conflict.

### F2 — Current date, time and timezone are given to the model on no path, and the deadline-prep task is not given its own deadline

- **Source and location.** Vellum injects a per-turn `<turn_context>` block at the tail of the user message with `current_time` as date, weekday, local time, UTC offset and IANA zone, resolved through a cascade (explicit → configured user zone → client zone → detected zone → host zone).
  - `assistant/src/plugins/defaults/turn-context/injectors.ts:1-60` (placement `prepend-user-tail`, line 53)
  - `assistant/src/plugins/defaults/turn-context/unified-turn-context.ts:101` (`current_time:` line)
  - `assistant/src/daemon/date-context.ts:379-415` (`resolveTurnTimezoneContext`), `:417-443` (`formatTurnTimestamp`)
  - https://github.com/vellum-ai/vellum-assistant/blob/8e0a4fd7fcfcd7c22fef9d579e733dc5c4cabec9/assistant/src/plugins/defaults/turn-context/unified-turn-context.ts
- **Why it is useful.** Eulen's product requirement for deadline-driven prep is `[DECIDED]`: "the student sets a date; Eulen proactively assembles material, practice questions or a study plan building toward it" (`EULEN_BACKEND_ARCHITECTURE.md:1357-1360`; `EULEN_UX_BLUEPRINT.md:655-659`). The task row stores `deadline_at` and the student's `timezone` (`eulen/agent/tasks.py:145-222`; `eulen/accounts/models.py:344`), and the scheduler reads `deadline_at` (`eulen/agent/tasks.py:325-340`). The model call that prepares the material receives neither: the prompt is built from `DEADLINE_PREP_INSTRUCTION_TEMPLATE` with the instruction only (`eulen/agent/tasks.py:106-110`, `:825-840`; call site `:477-486` passes `instruction`, not the deadline). Region A is language-only and byte-identical across students (`eulen/inference/prompt.py:208-216`), and no other context message carries a date.
- **How.** Idea only, written natively: a date/time/zone line in the student's profile timezone placed at the tail (after the history, before the question) so the cached prefix is unchanged, and the task's `deadline_at` plus the run instant in the deadline-prep prompt.
- **Proof (executed).** `context.assemble` was run for an English and an Arabic turn ("How many days until my exam on 3 December?", profile and one memory present). Scanning the assembled messages for four-digit years, ISO dates, month names, `UTC`, `today` and `now` returned one match per language, `December`, which is the student's own text. `DEADLINE_PREP_INSTRUCTION_TEMPLATE.format(instruction="Organic chemistry final")` produced a prompt containing no digit, no "deadline", "due" or "date". `grep -rniE "current date|today's date|current time|current_time|datetime\.now" eulen/inference eulen/chat/turn.py eulen/knowledge/routing.py` (excluding `metered.py` and `admission.py`) matched only `eulen/chat/turn.py:979` and `:1484`, neither of which is model-visible.
- **References.** `EULEN_BACKEND_ARCHITECTURE.md` §14 (`schedule_kind`, `deadline_at`), §8.2; `eulen/agent/scheduling.py:1-24` (IANA zone required for every task).
- **Target points.** `eulen/agent/tasks.py:106-110`, `:825-870`, `:477-486`; `eulen/inference/context.py:570-578`; `eulen/chat/turn.py` (`compose`, where the user row is read, to supply `User.timezone`); `eulen/accounts/models.py:344`.
- **Adoption type.** Native (idea); enhancement. No `[DECIDED]` or `[OPEN]` item is touched.

### F3 — A turn that streams no answer text is persisted `complete` with an empty answer and finished with `done`

- **Source and location.** Vellum detects a model turn with no visible text and re-queries once, appending a system notice after the existing history (prefix preserved), bounded to one re-query per run by a per-conversation mark that the `stop` hook clears.
  - `assistant/src/plugins/defaults/empty-response/hooks/post-model-call.ts:1-60` (contract), `:77-81` (`NUDGE_TEXT`), `:200-232` (empty-turn branch, one-shot mark, `decision = "continue"`)
  - `assistant/src/plugins/defaults/empty-response/hooks/stop.ts:1-22`; `nudge-state-store.ts:1-46`
  - https://github.com/vellum-ai/vellum-assistant/blob/8e0a4fd7fcfcd7c22fef9d579e733dc5c4cabec9/assistant/src/plugins/defaults/empty-response/hooks/post-model-call.ts
- **Why it is useful.** In Eulen `TurnRunner.run` writes whatever the stream produced (`eulen/chat/turn.py:980-1022`) and `_finish` marks the generation `COMPLETE` and stores `record.answer` with no emptiness check (`eulen/chat/turn.py:1254-1307`). `Finished.finish_reason` is read only inside `eulen/inference/client.py` (`grep -rn finish_reason eulen`: no other file). Empty answers are handled on the failure path only (`eulen/chat/conductor.py:1137-1161`, `_close_failed`; `tests/eulen/chat/test_turn_queue.py:592`). The student is charged for the call: the recorded row settled 1.627241 credits.
- **How.** Idea only, written natively, following the existing absorbed-cost pattern: detect an empty streamed answer after the stream loop, re-query once with the unchanged assembled context plus a trailing instruction, charge the re-query as platform cost (the pattern of `TurnRunner._regenerate`, `eulen/chat/turn.py:1121-1164`, `AbsorbedCause.CITATION_REGENERATION`).
- **Proof (executed).**
  1. *Occurrence on the live route.* `eval/thinking/runs/{primary,holdout,layout-ab}.jsonl` hold 1,091 turns run through the real `TurnRunner`: 982 `complete`, 109 `failed`. Exactly one `complete` turn has `answer_characters` 0: `primary.jsonl`, unit `edu-assessment-validity|en|low`, turn 2, `generation_id` `48e957c5-da5a-4e6f-97f7-780f3c4e5075`, `generation_output_tokens` 2, `reasoning_characters` 3, `first_delta_seconds` null, `latency_seconds` 21.794, `settled_credits` 1.627241, `error` null. Rate 1/982 = 0.102% (Wilson 95%: 0.018%–0.575%). Turn 1 of the same thread produced 5,057 characters.
  2. *Product behaviour.* A scratch pytest in a detached worktree of `origin/main` drove `POST /v1/threads/{id}/messages` against the real application with a transport that streams no content, `finish_reason` `stop`, 2 completion tokens. Result: events `['accepted','usage','done']`, assistant message content `''`, `deleted_at` None, generation status `complete`, `usage_output_tokens` 2.
- **References.** `EULEN_BACKEND_ARCHITECTURE.md` §18.9 Group B (closed list `AbsorbedCause`, `eulen/accounts/metering.py:201-215`); `CLAUDE.md` §6 and `EULEN_COMPETITIVE_LANDSCAPE.md` (a turn that ends without explanation is the category's sharpest complaint, quoted at `eulen/chat/turn.py:748-751`).
- **Target points.** `eulen/chat/turn.py:979-1022` (after the stream loop, before `_finish`), `:1121-1164` (pattern), `:1254-1307`; `eulen/agent/toolloop.py:225-227` (final completion returned without an emptiness check); `eulen/accounts/metering.py:201-215` and migration `eulen/data/migrations/versions/0018_exact_cost_ledger.py:65` (`absorbed_cause` is a native Postgres enum).
- **Adoption type.** Native (idea); enhancement with an enum migration. No `[DECIDED]` conflict.

### F4 — Per-turn latency phases (queue, retrieval, request, first reasoning/answer token, generation) are not recorded in production

- **Source and location.** Vellum stamps marks per turn and per provider call, serialises phases (queue and setup, memory and context retrieval, request preparation, time to first token with the token's kind `thinking`/`text`, generation), and persists them with the request log.
  - `assistant/src/daemon/turn-latency-tracker.ts:1-240` (`markFirstToken(kind)` at 155; `ttftMs` 208; `providerDurationMs` 211; `totalToFirstTokenMs` 218)
  - `assistant/src/daemon/turn-latency-sub-spans.ts:1-60`
  - `assistant/src/persistence/llm-request-log-store.ts:97` (`latencyBreakdown`); migration `assistant/src/persistence/migrations/310-llm-request-log-latency-breakdown.ts`
  - https://github.com/vellum-ai/vellum-assistant/blob/8e0a4fd7fcfcd7c22fef9d579e733dc5c4cabec9/assistant/src/daemon/turn-latency-tracker.ts
- **Why it is useful.** Eulen records no time to first event, first reasoning delta or first answer delta anywhere in `eulen/` (`grep -rniE "ttft|first_token|first_delta|time_to_first" eulen`: no match). The `generations` row carries `created_at` and token counts only (`eulen/chat/models.py:409-540`; `eulen/data/base.py`). `EULEN_BACKEND_ARCHITECTURE.md` §25.3 lists no latency metric except retrieval-source and academic-provider times; "Queue depth and wait time by priority class" (line 2304) has no recorder in `eulen/`: `grep -rn "queue_wait\|wait_ms\|queue_depth" eulen` matches nothing relevant; `eulen/inference/admission.py:528` takes `arrived` and `:552` takes `admitted_at`, but `Lease` carries `admitted_at` only (`:555`), and the only emitted queue record is the log line "Inference request queued" without a duration (`:541-544`). Sentry tracing is off by default (`config/base.py:159`, `sentry_traces_sample_rate` 0.0; `eulen/observability/` has no span or timer). The only first-token measurements are offline harness values, and they measure the first answer delta, not the first reasoning delta.
- **How.** Idea only, written natively: monotonic marks at turn start, queue admission, end of classification, end of retrieval, request sent, first `ReasoningDelta`, first `ContentDelta`, stream end; stored on the generation row or streamed to the existing analytics sink.
- **Proof (executed).** From `eval/thinking/runs/*.jsonl` (981 completed turns with a first answer delta): p50 93.2 s, p90 254.0 s, p95 386.9 s, p99 771.6 s, max 1,456.8 s; 66.9% of turns exceed 60 s and 37.7% exceed 120 s. For the three wire efforts students reach (medium / high / max): n 108 / 109 / 113, p50 78.4 / 117.8 / 132.1 s, p95 195.8 / 358.2 / 525.4 s. The capacity simulation reports "first token p95" of 54.5–240.1 s per phase (`eval/launch/capacity_sim/runs/38179744165/faults/report/report.md`). Production code writes none of these values.
- **References.** `eval/thinking/REPORT.md` §3.5; `OPERATIONS.md:532` (256K TTFT p50 ≈12 s); `EULEN_BACKEND_ARCHITECTURE.md` §25.3, §20.
- **Target points.** `eulen/chat/turn.py:883-1022` (`run`), `:359-395` (`translate`, where the first delta of each kind is seen); `eulen/inference/admission.py:528-555`; `eulen/chat/models.py:409-540` plus a migration; `eulen/analytics/streams.py` (new row type); `EULEN_BACKEND_ARCHITECTURE.md:2290-2305`.
- **Adoption type.** Native (idea); enhancement with schema addition.

### F5 — Count-bearing bilingual copy uses one fixed noun form; six of eight Arabic streak-milestone strings fall outside the CLDR category their noun form belongs to

- **Source and location.** Vellum's copy rules require ICU/CLDR plural categories for every count and state that Arabic has six forms: `clients/web/docs/I18N.md:108-123` ("Use ICU `plural`, and let the catalog own the grammar"; "Arabic has six. Any `? :` on a count is a bug outside English."). Direction comes from locale data, not a hand list: `clients/web/src/i18n/i18n.ts:74-100`.
  - https://github.com/vellum-ai/vellum-assistant/blob/8e0a4fd7fcfcd7c22fef9d579e733dc5c4cabec9/clients/web/docs/I18N.md
- **Why it is useful.** Eulen's server-side bilingual copy interpolates a count in exactly two strings, both for the streak milestone: `eulen/retention/copy.py:35-38` (Arabic `{days} أيام`) and `:117-120` (subject). Both use the plural noun form `أيام`. The milestone ladder is `MILESTONES = (3, 7, 14, 30, 60, 100, 200, 365)` (`eulen/retention/streak.py:52`). `§22.1` makes MSA an equal language; `tests/eulen/accounts/test_copy.py:1-60` checks that both languages exist, that Arabic is Arabic, forbidden register and placeholder-text markers; it checks no count agreement.
- **How.** Idea only, written natively: per-category variants in the bilingual string type, selected by the language's CLDR plural category for the count. `babel` 2.18.0 (BSD-3) is already locked as a dependency of `courlan` (`uv.lock:283-288`, `:559`) and ships the CLDR rules; it is not a declared direct dependency.
- **Proof (executed).** `babel.Locale("ar").plural_form` returned: 3 → few, 7 → few, 14 → many, 30 → many, 60 → many, 100 → other, 200 → other, 365 → many. `STREAK_MILESTONE.ar.format(days=d)` returned the identical noun form `أيام` for all eight rungs. Under traditional MSA number–noun agreement (3–10 plural noun; 11–99 singular accusative noun; 100+ singular genitive noun) the noun form matches the category for 2 of 8 rungs (3, 7) and differs for 6 of 8 (14, 30, 60, 100, 200, 365). English ("days") is correct for all eight (all ≥ 2). A scan of `eulen/**/*.py` for lines holding Arabic text and a `{placeholder}` returned 8 lines; the only count placeholders are the two streak strings.
- **References.** CLDR plural rules for `ar` as shipped in `babel` 2.18.0 (`PluralRule 'zero: n in 0, one: n in 1, two: n in 2, few: n mod 100 in 3..10, many: n mod 100 in 11..99'`); `EULEN_BACKEND_ARCHITECTURE.md` §22.1; `EULEN_VOICE.md`.
- **Target points.** `eulen/retention/copy.py:35-38`, `:117-120`, `:150-160` (`subject`, body writers); `eulen/accounts/copy.py` (`LocalisedText`); `tests/eulen/accounts/test_copy.py`; `pyproject.toml` (direct dependency declaration, `[project] dependencies`).
- **Adoption type.** Idea native; `babel` as a package, as is (BSD-3, already in `uv.lock`). Enhancement.

### F6 — Mechanical unused-code gate in CI (Vellum: knip)

- **Source and location.** Vellum runs an unused-code analyser on every pull request in four packages: `assistant/package.json:24-26` (`lint:unused`, `lint:unused:production`), `gateway/package.json:25`, `gateway/knip.json`, `credential-executor/knip.json`, invoked at `.github/workflows/pr-assistant.yaml:64`, `pr-gateway.yaml:47`, `pr-cli.yaml:47`, `pr-credential-executor.yaml:44`, `ci-main-credential-executor.yaml:42`. Its `AGENTS.md:124` states the same rule as `CLAUDE.md` §8.9 ("Proactively remove unused code during every change").
- **Why it is useful.** `CLAUDE.md` §8.9 forbids unused definitions in the repository. The project's gate is `ruff` rules `E W F I N UP B A C4 T20 SIM TID PTH RUF` (`pyproject.toml:528-543`), which cover unused imports and local variables only; CI runs `ruff check`, `ruff format --check` and `mypy --strict` (`.github/workflows/ci.yml:135-159`). No tool in `pyproject.toml`, `.pre-commit-config.yaml` or `ci.yml` reports unreferenced functions, methods or classes.
- **How.** `vulture` 2.16 (MIT) used as is, with decorator ignores and a name whitelist for framework hooks.
- **Proof (executed).** `vulture eulen config tools --min-confidence 60 --exclude "*/migrations/*"` with `--ignore-decorators` for router, validator, property, setter, static/class-method and override decorators returned 329 reports (261 variable, 34 attribute, 23 method, 11 function; no class report). The 34 function and method definitions were traced by `grep -w` across `eulen tools config vendors economics tests`: 20 are framework hooks, dynamic dispatch (`getattr(self, f"_route_{provider}")` at `tools/identity_bakeoff/mock_providers.py:270`), factories or name collisions; 14 are real — 5 with no reference anywhere in the repository and 9 referenced only from tests. At `--min-confidence 100` it returned 4 reports, all false positives (three settings-source parameters at `config/base.py:1801-1803`, one pydantic hook parameter at `eulen/workspace/diagrams.py:167`). Precision on definitions at the stated settings: 14 of 34 (41%).
- **References.** `CLAUDE.md` §8.9; `vulture` 2.16 licence MIT (package metadata).
- **Target points.** `pyproject.toml:232` (`[dependency-groups]` dev group); `.github/workflows/ci.yml:135-159` (lint job); `.pre-commit-config.yaml`; a whitelist module at the repository root.
- **Adoption type.** Package, as is (MIT; dev-only, not shipped).

---

## 2. Rejected

Every item below was examined and dropped. "Proof" is executed output or a traced path; a decided-item conflict states the item.

| ID | Item and source location | Reason | Proof |
|---|---|---|---|
| R-surrogates | Orphaned-surrogate stripping on every outbound request (`providers/outbound-request-sanitize.ts:1-96`) | Cause is JavaScript UTF-16 slicing (header lines 3-9). No Eulen path produces the input. | Pydantic rejects a lone surrogate in `TurnRequest.content` (`string_unicode`, python mode; "unexpected end of hex escape", JSON mode) — executed. `pypdfium2` decodes page text with `errors="ignore"` by default (`pypdfium2/_helpers/textpage.py:52,104`). A scan of 641 `.json`/`.jsonl`/`.jsonl.gz` files under `eval/` (including raw academic-API responses) found 0 lone-surrogate escapes. `httpx.Request(json=…)` with a lone surrogate raises `UnicodeEncodeError` (executed), so the failure exists only if such text arrives; none does. |
| R-xml-salvage, R-think-tags, R-refusal | XML tool-call salvage (`providers/xml-tool-call-salvage.ts`), `<think>` parsing (`util/think-tag-stream.ts`), refusal quarantine (`context/refusal-quarantine.ts`) | No occurrence on Eulen's route; refusal stop reason is Anthropic-specific (`empty-response/hooks/post-model-call.ts:9`: "Anthropic's safety classifier zeroed the response"). | 1,514 answer strings (`eval/thinking/runs/*.jsonl`, `eval/economics/*.jsonl`, `eval/gold/*/answers.jsonl`) contain 0 `<think>`/`</think>` tags, 0 `DSML`/`<function_calls`/`<invoke`/`<tool_call>` markers, 0 refusal phrases (regex scan, executed). |
| R-max-tokens-continue | Auto-resume of a turn cut at the output cap (`plugins/defaults/max-tokens-continue/hooks/post-model-call.ts`; `agent/loop.ts:2697`) | No truncation observed at the caps students reach. | Largest output / cap in `eval/thinking/runs`: medium 14,176 / 32,000; high 27,530 / 48,000; max 35,358 / 64,000 (the caps were doubled on 2026-11-05 to 64,000 / 96,000 / 128,000, so the headroom is wider than recorded). One `low`-arm turn produced 17,007 output tokens against today's `low` cap 16,000 (`config/base.py`); `low` is the internal rung (`config/base.py`) and `finish_reason` is not recorded in any eval artifact. Behaviour when it occurs, executed: stream cut with `finish_reason` `length` → events `['accepted','delta','usage','done']`, content persisted as given, status `complete`. |
| R-idf | IDF-weighted keyword arm from the rare-term lane (`memory/v3/rare-term-lane.ts:1-120`) | No effect. | Product ranking with `_scores` replaced by an IDF-weighted keyword share (df over the student's store), hybrid mode, 160 queries: nDCG at 26 slots, 200-fact stores 0.6885 → 0.6883, difference −0.0002 [−0.0023, +0.0016]; 30-fact stores +0.0011 [−0.0002, +0.0031] (paired percentile bootstrap, 10,000 resamples, seed 20261003). |
| R-anisotropy | Mean-centering and principal-component removal on embeddings (`memory/anisotropy.ts:1-60`, Mu & Viswanath) | Gain is confined to ordering inside the delivered selection; the delivered set does not change significantly. | Memory arm, product pipeline, vectors transformed before `service.add` and for queries, fit on tune-split fact vectors (label-free), hybrid mode, 160 queries: 200-fact stores nDCG +0.0062 persona-clustered [+0.0008, +0.0118] (k=1), +0.0059 [+0.0005, +0.0112] (mean only); 30-fact stores +0.0021 [+0.0007, +0.0036]. Fit on corpus-chunk vectors instead: +0.0041 [+0.0001, +0.0085] (k=1), +0.0035 [−0.0004, +0.0078] (mean only). Delivered selection (standing + top 20), 200-fact stores: topical recall +0.0135 [−0.0104, +0.0375] pooled, Arabic 0.0000 [−0.0437, +0.0437]; recall +0.0049 [−0.0016, +0.0118]. Corpus vector-only nDCG@8 on `eval/gold/v2` (211 pairs, 396 chunks; baseline 0.8431 en / 0.8579 ar reproduced): k=1 en +0.0035 [0.0000, +0.0104], ar +0.0149 [+0.0023, +0.0307]. `eval/memory/PREREGISTRATION.md` records the held-out split as already consumed. |
| R-scheduling | Cron/RRULE engine, timezone fallback, jittered retry policy (`schedule/recurrence-engine.ts`, `schedule-timezone.ts`, `retry-backoff.ts`, `retry-policy.ts`) | Eulen has each capability. | `eulen/agent/scheduling.py:1-24` (RRULE via `python-dateutil`, IANA zone required, DST gaps rejected, overlaps resolved to the earlier instant, 5-minute floor); `eulen/worker.py:215-217` (2 s doubling, 60 s cap, 5 tries). Jitter: 0 mentions of jitter, lockstep or thundering herd in `eval/launch/capacity_sim/REPORT.md`; no measured retry collision. |
| R-compaction-circuit | Compaction circuit breaker, tiered overflow reducer, estimator calibration (`agent/compaction-circuit.ts`; `ARCHITECTURE.md` "Context Overflow Recovery"; `context/estimator-calibration.ts`) | No measured context overflow; estimate within 2% of the provider count. | 262,144-token prompts: 200/200 succeeded, estimate +1.94% (`OPERATIONS.md:532`; `EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 3); token estimate reconciled to the provider count on every generation (`eulen/chat/turn.py:1309-1316`). |
| R-untrusted-fence | Untrusted-content fencing with boundary escaping (`security/untrusted-content.ts`) | Present in Eulen. | `eulen/inference/wire.py:108-114` and `eulen/knowledge/passages.py:218-230` neutralise delimiter look-alikes in attachment and passage text; `eulen/knowledge/external/sanitize.py` (716 lines) cleans fetched pages. |
| R-redaction | Prefix-pattern secret scanning in logs (`util/log-redact.ts`, `security/secret-patterns.ts`, `secret-scanner.ts`) | Eulen holds no user-supplied third-party credentials; its own are scrubbed by value. | `eulen/observability/redaction.py:1-205`: every configured secret value (`eulen/observability/logging.py:88`) plus bearer/basic, JWT, Stripe `sk_`/`rk_`/`whsec_` and URL-userinfo patterns; content and credential-named fields redacted by name. |
| R-ssrf | URL safety and egress proxy (`tools/network/url-safety.ts`, `outbound-proxy/`, `packages/egress-proxy`) | Present in Eulen. | `eulen/knowledge/external/guard.py:1-80` (scheme allowlist, userinfo, legacy IPv4 spellings, resolve-validate-pin, per-hop redirect check). |
| R-search-providers | Web-search provider catalog: Perplexity, Brave, Tavily, Firecrawl, Keenable, fastCRW, SearXNG, TinyFish, Exa, Serply (`meta/web-search-provider-catalog.json`, parsed in full) | `[DECIDED]`/closed conflicts. | Brave primary, Tavily secondary, settled by measurement 2026-09-17 (`EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 7, §32.11); Exa and Firecrawl measured and not adopted on the academic rung (§33.1 item 6); Firecrawl hosted-only (§32.42) — fastCRW is Firecrawl-compatible (`tools/network/firecrawl-compat.ts`); SearXNG's `LICENSE` is the GNU Affero General Public License v3 (`github.com/searxng/searxng` commit `b00212a8366131936856b726ed4dd9bd281e4d7e`, read), the excluded class in §28 (`pyproject.toml:108`). |
| R-model-catalog | Model/provider catalogue and routing (`meta/llm-provider-catalog.json`, `providers/model-catalog.ts`, `providers/call-site-routing.ts`, `providers/fallback-breaker.ts`, `subagent/consult-*.ts`, `skills/llm-cost-optimizer/SKILL.md`) | `[DECIDED]` conflict. | DeepInfra serving DeepSeek-V4-Flash-0731, single model, no selector (`EULEN_BACKEND_ARCHITECTURE.md` §1 line 75, §3 table, §4.2.1); catalogue entries for other DeepSeek builds (Fireworks `deepseek-v4p1-flash`, `supportsVision` true) are other provider/model pairings. |
| R-memory-architecture | Markdown concept-page memory with an agent consolidator, tiers v1–v3 and Qdrant (`plugins/defaults/memory/**`, `docs/architecture/memory.md`) | `[DECIDED]` conflict. | Structured-fact-primary, vector-secondary hybrid on Postgres; "not a third-party memory framework" (`EULEN_BACKEND_ARCHITECTURE.md` §11.1; `EULEN_MEMORY_ARCHITECTURE.md` §2). Only F1's placement mechanism is separable and is filed there. |
| R-recall-agent | Recall sub-agent with validated citation ids (`memory/context-search/agent-protocol.ts:1-60`) | Weaker than Eulen's check. | Eulen verifies each quoted span as a literal substring of its cited chunk (`EULEN_BACKEND_ARCHITECTURE.md` §10.12; `eulen/knowledge/citations.py`). |
| R-proactive-outreach | Heartbeat, notification decision engine, home feed, conversation starters (`heartbeat/`, `notifications/`, `home/`; `GLOSSARY.md` "Heartbeat") | `[DECIDED]` conflict. | "No notification category exists purely to drive re-engagement … enforced by the category enum being closed" (`EULEN_BACKEND_ARCHITECTURE.md:1668`); "Silence is the default" (`:1658`); `CLAUDE.md` §5 items 2 and 6. |
| R-home-feed | Suggested prompts / greeting generation (`home/`, `runtime/routes/conversation-starter-routes.ts`) | No demonstrated value. | No Eulen document or measurement names the need; `CLAUDE.md` §5 item 2 allows only reflection of data the student gave. |
| R-image-fallback | Image captioning for text-only models (`plugins/defaults/image-fallback`) | Outside the decided pairing. | Text-only served model; OCR at ingestion (`EULEN_BACKEND_ARCHITECTURE.md` §32.12); a vision-capable model returns to the founders (§33.1 item 5). |
| R-pdf-export | Markdown→PDF through headless Chromium (`runtime/routes/document-pdf-renderer.ts:1-60`) | No defect measured in the incumbent. | Eulen renders with WeasyPrint (`EULEN_BACKEND_ARCHITECTURE.md` §32.18); Arabic shaping and direction are acceptance-tested per format (`eulen/workspace/export/__init__.py:4-8`). |
| R-title | Title hygiene heuristics (`util/short-title.ts`, `plugins/defaults/title-generate`) | Occurrence unmeasured. | No generated title is recorded in any `eval/` artifact (`grep` for title fields: only corpus and identity files); `eulen/chat/titles.py:clean` returns `None` on empty and bounds length at 80 (`MAX_TITLE_LENGTH`). |
| R-provider-rejection-log | Bounded upstream error-body logging (`daemon/provider-rejection-log-fields.ts:1-124`) | Occurrence unmeasured. | `eulen/inference/client.py:translate` drops the provider body by design (`eulen/inference/client.py:449-492`); every failed turn is recorded as `provider_unavailable`; no artifact separates rejection from timeout; the 109 eval failures are attributed to timeouts in `eval/thinking/REPORT.md` §3.5. |
| R-activation | Activation-funnel telemetry (`assistant/docs/activation-funnel-telemetry.md`, `telemetry/activation-funnel.ts`) | Product-specific onboarding rail; `[DECIDED]` conflict if gated. | Onboarding fields are optional and non-blocking (`CLAUDE.md` §1, §5 item 1; `EULEN_BACKEND_ARCHITECTURE.md` §5.4). |
| R-contract-drift | Committed OpenAPI spec with `--check` in CI (`assistant/scripts/generate-openapi.ts`; `pr-assistant.yaml:200-231`) | No consumer in the project to measure drift against. | Route-path sets are pinned (`tests/eulen/test_main.py:41,158`; `.github/workflows/ci.yml:723`); no client of `/openapi.json` exists in the repository. |
| R-conversation-search | Global/lexical search over conversations (`runtime/routes/global-search-routes.ts`, `messages-lexical-routes.ts`) | No demonstrated value. | `eulen/chat/router.py:192-212` lists threads newest-first with a cursor and no query; `EULEN_UX_BLUEPRINT.md` and `EULEN_COMPETITIVE_LANDSCAPE.md` contain no requirement for it (`grep`). |
| R-docs-search | Docs-site lexical search and `llms.txt` mirrors (`clients/docs/src/lib/docs/search`) | No analogue. | Eulen serves no documentation site. |
| R-copy-lint | Generic-examples pre-commit scan, user-facing-copy review skill (`scripts/check-generic-examples.ts`, `.cursor/skills/vellum-user-facing-copy`) | Eulen has mechanical copy checks. | `tests/eulen/accounts/test_copy.py:1-60` (both languages present, Arabic script, placeholders, forbidden register) over every `LocalisedText`. |
| R-benchmark-dimensions | Assistant benchmarking dimensions incl. prompt-injection resistance (`benchmarking/assistant-benchmarking-dimensions.md`) | Needs inference spend; not runnable here. | No inference credential in the session. Retrieved material is fenced as data (R-untrusted-fence). |
| R-deptry | Unused-dependency analysis (knip `dependencies`/`unlisted`) via `deptry` | No gain. | `deptry .` returned 120 issues: DEP001 15 (the local `eulen_economics` package), DEP002 1 (`asyncpg`, the SQLAlchemy driver named by URL), DEP003 62, DEP004 42 (ingestion-image packages declared in a dependency group, `pyproject.toml:232-240`; `EULEN_BACKEND_ARCHITECTURE.md` §32.1). No unused dependency found. |
| R-gateway-channels | Webhook ingress, channel adapters, telephony, trust/risk classifier (`gateway/src/**`) | Out of scope. | Eulen is a web-only HTTP/SSE backend; its only webhook is Stripe (`EULEN_BACKEND_ARCHITECTURE.md` §1, §19). |

---

## 3. Coverage ledger

### 3.1 Source units (Source 1)

All 14,363 tracked files are assigned to exactly one unit below (assignment total checked: 0 unassigned). Class: READ = at least one file body read (ranges in Method); STRUCT = inventory, names and leading comments only; OOD = out of domain, classified from unit name, counts and leading-comment sample (file bodies not read). Test files are never read; they are counted.

| Unit | Source files | Source LOC | Test files | Test LOC | Class | Method | Note |
|---|---|---|---|---|---|---|---|
| `root docs: ARCHITECTURE.md, GLOSSARY.md, CONSTITUTION.md, AGENTS.md, README.md, CONTRIBUTING.md, SECURITY.md, CODE_OF_CONDUCT.md, LICENSE` | 9 | 2,348 | 0 | 0 | READ | INV; ARCHITECTURE.md 1-60 (index, invariants); GLOSSARY.md full; CONSTITUTION.md 1-30; AGENTS.md grep (dead-code rule, OpenAPI regeneration rule); LICENSE header (MIT) | no finding |
| `root config: package.json, bun.lock, bunfig.toml, setup.sh, socket.yml, test-preload.ts, *.log, dotfiles` | 18 | 7,960 | 0 | 0 | STRUCT | INV | build/tooling metadata; not read |
| `.github/workflows (56 files), .github/actions, CODEOWNERS, templates` | 64 | 12,688 | 0 | 0 | READ | INV; pr-assistant.yaml grep (lint:unused line 64, openapi-check lines 200-231); pr-native-drift.yaml 1-60; remaining workflows by name only | F6 source (lint:unused); R-contract-drift |
| `.githooks` | 7 | 1,898 | 0 | 0 | STRUCT | INV; README header | git hooks invoking scripts/check-generic-examples.ts |
| `.claude, .cursor (agent skills for contributors)` | 17 | 1,298 | 0 | 0 | READ | INV; .cursor/skills/vellum-user-facing-copy/SKILL.md full; other skills by name | R-copy-lint |
| `assets, patches` | 10 | 17,328 | 0 | 0 | OOD | INV | binary/brand assets and dependency patch files for native clients |
| `benchmarking` | 4 | 322 | 0 | 0 | READ | INV; assistant-benchmarking-dimensions.md full; gateway bench scripts by header | R-benchmark-dimensions |
| `docs (root)` | 10 | 3,046 | 0 | 0 | READ | INV; internal-reference.md headings (grep) + lines 386-470 (SSE) ; others by name | no finding |
| `meta (provider catalogs, feature flags)` | 12 | 3,919 | 1 | 70 | READ | INV; web-search-provider-catalog.json parsed in full; llm-provider-catalog.json parsed (structure + DeepSeek entries); feature-flag-registry.json by name | R-search-providers; R-model-catalog |
| `scripts` | 36 | 6,303 | 6 | 1,503 | READ | INV; check-generic-examples.ts 1-60; others by header | R-copy-lint |
| `plugins/ (marketplace, mcp-catalog, assets, caveman)` | 198 | 4,958 | 0 | 0 | OOD | INV; caveman/postinstall.ts and marketplace.json by name | plugin marketplace/MCP catalog; Eulen has no plugin runtime (modular monolith, EULEN_BACKEND_ARCHITECTURE.md §2.1) |
| `skills/ (bundled skills: 80 directories)` | 277 | 48,996 | 21 | 2,436 | READ | INV; llm-cost-optimizer/SKILL.md full; all other SKILL.md/directory names scanned in the inventory | third-party integrations (gmail, doordash, slack, voice, oauth…); R-model-catalog for llm-cost-optimizer |
| `assistant/ (root files, docker, examples, eslint-rules, scripts, docs)` | 54 | 11,063 | 1 | 122 | READ | INV; docs/architecture/memory.md full; docs/activation-funnel-telemetry.md 1-140; docs/error-handling.md 1-120; ARCHITECTURE.md (assistant) headings + context-overflow, web-search-normalization, SSE-lifecycle sections; remaining docs by header; scripts by name | F1 source (memory.md); R-activation; R-compaction-circuit |
| `assistant/ root files (ARCHITECTURE.md, AGENTS.md, openapi.yaml, package.json, tsconfig…)` | 29 | 45,400 | 0 | 0 | READ | INV; ARCHITECTURE.md headings and cited sections; package.json scripts grep; openapi.yaml by sweep only |  |
| `assistant/src/a2a` | 6 | 461 | 4 | 1,008 | OOD | INV; HDRV(2-file sample) | agent-to-agent protocol; no Eulen analogue |
| `assistant/src/acp` | 18 | 6,015 | 25 | 10,075 | OOD | INV; HDRV(2-file sample) | Agent Client Protocol for coding agents |
| `assistant/src/activation` | 2 | 1,422 | 2 | 1,815 | STRUCT | INV; HDRV(2-file sample); docs/activation-funnel-telemetry.md 1-140 | R-activation |
| `assistant/src/agent` | 7 | 4,618 | 5 | 1,160 | READ | INV; HDRV(all files); compaction-circuit.ts full; loop.ts 2670-2740; history-repair.ts header; tool-result-follow-up.ts header | R-compaction-circuit; R-max-tokens-continue (loop site) |
| `assistant/src/api` | 143 | 9,346 | 13 | 904 | STRUCT | INV; HDRV(2-file sample) (zod response/event schemas; 113 files in api/events) | R-contract-drift |
| `assistant/src/approvals` | 10 | 4,048 | 0 | 0 | OOD | INV; HDRV(2-file sample) | guardian approval flows for third-party channels |
| `assistant/src/apps` | 7 | 2,285 | 0 | 0 | OOD | INV; HDRV(2-file sample) | assistant-built apps |
| `assistant/src/archive` | 1 | 23 | 1 | 32 | OOD | INV; HDRV(2-file sample) | workspace archive |
| `assistant/src/avatar` | 13 | 1,744 | 6 | 2,053 | OOD | INV; HDRV(2-file sample) | avatars |
| `assistant/src/background-wake` | 3 | 477 | 4 | 1,857 | OOD | INV; HDRV(2-file sample) | agent wake-ups |
| `assistant/src/backup` | 5 | 1,110 | 5 | 1,350 | OOD | INV; HDRV(2-file sample) | local workspace backup |
| `assistant/src/browser` | 4 | 793 | 1 | 157 | OOD | INV; HDRV(2-file sample) | browser control |
| `assistant/src/browser-session` | 8 | 487 | 1 | 301 | OOD | INV; HDRV(2-file sample) | browser control sessions |
| `assistant/src/bundler` | 8 | 2,326 | 1 | 36 | OOD | INV; HDRV(2-file sample) | app bundler |
| `assistant/src/calls` | 62 | 22,869 | 28 | 23,341 | OOD | INV; NAMES+HDRV(2-file sample) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1) |
| `assistant/src/channels` | 10 | 1,714 | 6 | 1,865 | OOD | INV; HDRV(2-file sample) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1) |
| `assistant/src/cli` | 195 | 46,507 | 116 | 38,839 | OOD | INV; NAMES+HDRV(2-file sample) | operator CLI of the local assistant |
| `assistant/src/config` | 282 | 35,441 | 56 | 9,109 | STRUCT | INV; NAMES+HDRV(2-file sample); 184 bundled-skill files by name | settings schemas (zod); Eulen uses pydantic-settings (pyproject.toml) |
| `assistant/src/contacts` | 11 | 2,278 | 4 | 1,138 | OOD | INV; HDRV(2-file sample) | contact/trust model for third-party channels |
| `assistant/src/context` | 10 | 4,415 | 0 | 0 | READ | INV; HDRV(2-file sample) (all 10 files); outbound-sanitize.ts 1-80; refusal-quarantine.ts 1-60; token-estimator/estimator-calibration/compactor headers | R-surrogates; R-refusal; R-compaction-circuit |
| `assistant/src/conversations` | 4 | 996 | 3 | 1,165 | STRUCT | INV; HDRV(2-file sample) | conversation metadata |
| `assistant/src/credential-execution` | 8 | 1,510 | 2 | 290 | OOD | INV; HDRV(2-file sample) | credential vault execution |
| `assistant/src/credential-health` | 1 | 916 | 0 | 0 | OOD | INV; HDRV(2-file sample) | credential vault health |
| `assistant/src/daemon` | 159 | 62,278 | 55 | 13,372 | READ | INV; NAMES+HDRV(2-file sample) (159 files); turn-latency-tracker.ts full; turn-latency-sub-spans.ts 1-60; provider-rejection-log-fields.ts full; date-context.ts exports + 365-443; chat-credential-redaction/credential-transcript-scrub headers | F2 source (date-context.ts); F4 source (turn-latency-*.ts); R-provider-rejection-log |
| `assistant/src/desktop` | 23 | 4,431 | 15 | 4,002 | OOD | INV; HDRV(2-file sample) | desktop client integration |
| `assistant/src/documents` | 3 | 1,497 | 1 | 338 | STRUCT | INV; HDRV(2-file sample) | document editor tools |
| `assistant/src/email` | 3 | 321 | 2 | 311 | OOD | INV; HDRV(2-file sample) | mailbox integration |
| `assistant/src/embedded` | 1 | 42 | 0 | 0 | OOD | INV | embedded runtime shim |
| `assistant/src/export` | 2 | 297 | 1 | 143 | OOD | INV; HDRV(2-file sample) | workspace export |
| `assistant/src/followups` | 2 | 184 | 0 | 0 | STRUCT | INV; HDRV(2-file sample) | assistant follow-up reminders |
| `assistant/src/heartbeat` | 2 | 1,466 | 2 | 909 | STRUCT | INV; NAMES+HDRV(2-file sample); GLOSSARY.md 'Heartbeat' | R-proactive-outreach |
| `assistant/src/home` | 15 | 3,111 | 8 | 2,829 | STRUCT | INV; HDRV(2-file sample); ARCHITECTURE.md on-demand home content section heading | R-home-feed |
| `assistant/src/hooks` | 5 | 1,597 | 1 | 201 | STRUCT | INV; NAMES+HDRV(2-file sample) | plugin hook loader |
| `assistant/src/i18n` | 6 | 256 | 1 | 137 | STRUCT | INV; HDRV(2-file sample) | server-side locale helpers (6 files) |
| `assistant/src/inbound` | 6 | 930 | 2 | 554 | OOD | INV; HDRV(2-file sample) | inbound channel messages |
| `assistant/src/ipc` | 20 | 3,329 | 37 | 7,790 | OOD | INV; HDRV(2-file sample) | local IPC to clients |
| `assistant/src/live-voice` | 20 | 15,646 | 40 | 28,165 | OOD | INV; HDRV(2-file sample) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1) |
| `assistant/src/mcp` | 13 | 2,809 | 16 | 2,288 | OOD | INV; HDRV(2-file sample) | MCP client |
| `assistant/src/media` | 10 | 1,355 | 2 | 248 | OOD | INV; HDRV(2-file sample) | media handling for clients |
| `assistant/src/messaging` | 65 | 14,108 | 34 | 10,312 | OOD | INV; NAMES+HDRV(2-file sample) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1) |
| `assistant/src/monitoring` | 30 | 5,215 | 24 | 3,866 | STRUCT | INV; NAMES+HDRV(2-file sample) (process/resource/OOM monitors, DB integrity, recovery/*) | host-process monitoring of a local daemon; Eulen sweeper covers stalled turns (eulen/chat/conductor.py) |
| `assistant/src/notifications` | 54 | 15,408 | 25 | 12,951 | STRUCT | INV; NAMES+HDRV(2-file sample); ARCHITECTURE.md notification section heading list | R-proactive-outreach |
| `assistant/src/oauth` | 19 | 6,257 | 7 | 3,620 | OOD | INV; HDRV(2-file sample) | third-party OAuth |
| `assistant/src/onboarding` | 3 | 836 | 2 | 383 | STRUCT | INV; HDRV(2-file sample) | onboarding events |
| `assistant/src/outbound-proxy` | 10 | 1,582 | 0 | 0 | STRUCT | INV; HDRV(2-file sample) | sandbox egress proxy; R-ssrf |
| `assistant/src/permissions` | 15 | 3,549 | 8 | 4,142 | OOD | INV; HDRV(2-file sample) | tool permission/trust rules |
| `assistant/src/persistence` | 453 | 61,189 | 120 | 21,335 | STRUCT | INV; NAMES+HDRV(2-file sample) (73 non-migration files); 335 migration files by name | local SQLite persistence; Eulen uses Postgres + Alembic |
| `assistant/src/platform` | 7 | 1,485 | 6 | 2,514 | OOD | INV; HDRV(2-file sample) | managed-platform client |
| `assistant/src/playbooks` | 2 | 154 | 0 | 0 | OOD | INV | playbooks |
| `assistant/src/plugin-api` | 20 | 2,604 | 10 | 1,324 | STRUCT | INV; HDRV(2-file sample) | plugin API surface re-exports |
| `assistant/src/prompts` | 21 | 3,105 | 4 | 632 | STRUCT | INV; HDRV(all files) (21 files); cache-boundary.ts header | Anthropic cache-boundary markers; Eulen route is automatic prefix cache |
| `assistant/src/providers` | 113 | 33,972 | 90 | 25,762 | READ | INV; HDRV(all files) (113 files); outbound-request-sanitize.ts, malformed-tool-call.ts, unparseable-tool-args.ts, weak-open-model.ts, stop-reasons.ts, openai/coerce-object-args.ts full; xml-tool-call-salvage.ts 1-60; openai/chat-completions-provider.ts 140-230 and 440-610 | R-surrogates; R-xml-salvage; R-model-catalog |
| `assistant/src/routes` | 4 | 743 | 2 | 304 | STRUCT | INV; HDRV(2-file sample) | route glue |
| `assistant/src/runtime` | 356 | 118,373 | 230 | 77,881 | READ | INV; NAMES+HDRV(2-file sample) (356 files); routes/messages-lexical-routes.ts full; routes/document-pdf-renderer.ts 1-60; file lists of runtime/ and runtime/routes/ | R-conversation-search; R-pdf-export |
| `assistant/src/schedule` | 23 | 6,582 | 10 | 2,971 | READ | INV; NAMES+HDRV(2-file sample); recurrence-engine.ts, schedule-timezone.ts, retry-backoff.ts, retry-policy.ts full | R-scheduling |
| `assistant/src/security` | 26 | 5,939 | 6 | 1,089 | READ | INV; NAMES+HDRV(2-file sample) (26 files); untrusted-content.ts full; secret-patterns.ts full; secret-scanner.ts 1-60 | R-untrusted-fence; R-redaction |
| `assistant/src/sequence` | 7 | 1,786 | 0 | 0 | OOD | INV | email sequences |
| `assistant/src/services` | 2 | 160 | 0 | 0 | STRUCT | INV | service glue |
| `assistant/src/signals` | 5 | 814 | 0 | 0 | STRUCT | INV; NAMES+HDRV(2-file sample) | cancel/undo signals |
| `assistant/src/skills` | 32 | 7,127 | 4 | 416 | STRUCT | INV; HDRV(2-file sample) | skill loader |
| `assistant/src/stt` | 8 | 2,069 | 7 | 1,692 | OOD | INV; HDRV(2-file sample) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1) |
| `assistant/src/subagent` | 9 | 3,652 | 4 | 367 | STRUCT | INV; HDRV(all files) (9 files) | R-model-catalog |
| `assistant/src/telegram` | 2 | 599 | 1 | 585 | OOD | INV; HDRV(2-file sample) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1) |
| `assistant/src/telemetry` | 27 | 5,592 | 21 | 6,930 | READ | INV; NAMES+HDRV(2-file sample) (27 files); turn-outcome.ts full; activation-funnel doc | R-activation |
| `assistant/src/theme` | 1 | 304 | 1 | 269 | OOD | INV | UI theme |
| `assistant/src/tools` | 163 | 45,012 | 67 | 24,320 | STRUCT | INV; NAMES+HDRV(2-file sample) (163 files); tools/network file list and web-search-error.ts header | R-search-providers |
| `assistant/src/tts` | 20 | 4,266 | 13 | 5,669 | OOD | INV; HDRV(2-file sample) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1) |
| `assistant/src/types` | 3 | 192 | 0 | 0 | STRUCT | INV | type declarations |
| `assistant/src/usage` | 5 | 705 | 1 | 109 | STRUCT | INV; NAMES+HDRV(2-file sample) (5 files) | usage attribution |
| `assistant/src/util` | 70 | 9,092 | 22 | 2,254 | READ | INV; NAMES+HDRV(2-file sample) (70 files); short-title.ts full; log-redact.ts 1-80; think-tag-stream.ts header | R-title; R-redaction; R-think-tags |
| `assistant/src/watch` | 3 | 2,074 | 3 | 2,251 | OOD | INV; NAMES+HDRV(2-file sample) | screen-watch sessions |
| `assistant/src/watcher` | 13 | 3,764 | 4 | 1,585 | STRUCT | INV; NAMES+HDRV(2-file sample) (13 files) | third-party event watchers |
| `assistant/src/workflows` | 8 | 4,094 | 10 | 5,457 | STRUCT | INV; NAMES+HDRV(2-file sample) | workflow engine |
| `assistant/src/workspace` | 182 | 26,711 | 12 | 2,067 | STRUCT | INV; NAMES+HDRV(2-file sample) (182 files; 168 migration files) | local workspace files/migrations |
| `assistant/src/__tests__` | 0 | 0 | 1,317 | 527,666 | STRUCT | INV (names only) | assistant-wide tests (1,317 files); not read |
| `assistant/src/plugins/defaults/empty-response` | 5 | 363 | 0 | 0 | READ | INV; hooks/post-model-call.ts, hooks/stop.ts, nudge-state-store.ts full | F3 source |
| `assistant/src/plugins/defaults/max-tokens-continue` | 4 | 229 | 0 | 0 | READ | INV; hooks/post-model-call.ts full; stop.ts, continue-state-store.ts headers | R-max-tokens-continue |
| `assistant/src/plugins/defaults/turn-context` | 3 | 365 | 0 | 0 | READ | INV; injectors.ts full; unified-turn-context.ts 1-140 | F2 source |
| `assistant/src/plugins/defaults/title-generate` | 3 | 204 | 0 | 0 | READ | INV; hooks/user-prompt-submit.ts full | R-title |
| `assistant/src/plugins/defaults/memory` | 212 | 62,458 | 177 | 75,860 | READ | INV; NAMES (389 files); AGENTS.md headings; anisotropy.ts full; v3/rare-term-lane.ts 1-120; v3/injector.ts 1-80; tail-reinjection-strip.ts 1-50; context-search/agent-protocol.ts 1-60; ../docs/architecture/memory.md full | F1 source; R-anisotropy; R-idf; R-memory-architecture; R-recall-agent |
| `assistant/src/plugins/defaults/compaction` | 7 | 2,021 | 0 | 0 | STRUCT | INV; NAMES (7 files) | R-compaction-circuit |
| `assistant/src/plugins/defaults/image-fallback` | 14 | 1,272 | 3 | 1,781 | STRUCT | INV; NAMES | R-image-fallback |
| `assistant/src/plugins/defaults/image-recovery` | 6 | 565 | 0 | 0 | STRUCT | INV; NAMES | image downscale on provider rejection; text-only Eulen model |
| `assistant/src/plugins/defaults/channel` | 2 | 125 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/documents` | 2 | 151 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/exploration-drift` | 2 | 333 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/platform-hosted` | 2 | 240 | 1 | 218 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/session` | 2 | 108 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/surface-completion-nudge` | 4 | 387 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/task-progress-nudge` | 2 | 229 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/task-progress` | 5 | 217 | 2 | 450 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/tool-error` | 2 | 151 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/tool-result-truncate` | 3 | 135 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins/defaults/workspace` | 2 | 454 | 0 | 0 | STRUCT | INV; NAMES | agent-loop nudges/injectors tied to tool-using local assistant |
| `assistant/src/plugins (non-default: loader, registry, types, external plugins)` | 26 | 5,468 | 5 | 939 | STRUCT | INV; HDRV(sample) (21 non-default files) | plugin runtime; Eulen has none |
| `assistant/src root files (cli.ts, index.ts, version.ts, windows-compiled-*.ts)` | 8 | 999 | 0 | 0 | STRUCT | INV | entrypoints |
| `gateway/ (ARCHITECTURE.md, AGENTS.md, README.md, openapi.json, scripts, package files)` | 14 | 4,869 | 0 | 0 | READ | INV; ARCHITECTURE.md headings (grep); knip.json full; package.json grep | F6 source (lint:unused) |
| `gateway/src (webhook ingress, channel adapters, telephony, auth, risk classifier, db, http, ipc)` | 657 | 89,328 | 315 | 117,291 | OOD | INV; HDRV(sample); ARCHITECTURE.md headings; sweep hits triaged (dedup-cache.ts, retryable-fetch.ts, exponential-backoff.ts, rate-limit-helpers.ts by header) | telephony/voice/messaging-channel surface; Eulen is a web-only HTTP/SSE backend with no voice, telephony or third-party messaging channel (EULEN_BACKEND_ARCHITECTURE.md §1); Eulen webhook ingress is Stripe-only (eulen/billing/router.py); R-gateway-channels |
| `credential-executor` | 25 | 3,491 | 15 | 3,930 | OOD | INV; HDRV(sample); src/log-redact.ts by sweep | separate credential vault process; R-redaction |
| `cli (operator CLI package)` | 136 | 41,377 | 104 | 30,538 | OOD | INV; HDRV(sample) | operator CLI of the local assistant |
| `clients/web (React web app)` | 2,987 | 586,340 | 1,480 | 443,870 | READ | INV; docs/I18N.md 1-140; src/i18n/i18n.ts grep (dir from Intl.Locale); sweep hits triaged (sse-service, stream-debug, relative-time) | F5 source (docs/I18N.md); frontend; the Eulen backend repository has no frontend |
| `clients/docs (Next.js public docs site; serves www.vellum.ai/docs)` | 264 | 41,107 | 14 | 1,804 | READ | INV; README.md 1-60; page route list; src/lib/docs/search file list | in-repo mirror of the www.vellum.ai/docs section; marketing site (www.vellum.ai root) not in repo; R-docs-search |
| `clients/android` | 258 | 16,268 | 22 | 4,802 | OOD | INV; HDRV(sample) | native Android client; native clients are out of Eulen backend scope (EULEN_BACKEND_ARCHITECTURE.md §1 platform scope) |
| `clients/ios` | 233 | 21,170 | 11 | 2,159 | OOD | INV; HDRV(sample) | native iOS client; native clients are out of Eulen backend scope (EULEN_BACKEND_ARCHITECTURE.md §1 platform scope) |
| `clients/macos` | 167 | 31,374 | 36 | 19,003 | OOD | INV; HDRV(sample) | Electron/macOS client; native clients are out of Eulen backend scope (EULEN_BACKEND_ARCHITECTURE.md §1 platform scope) |
| `clients/windows` | 144 | 15,019 | 30 | 4,588 | OOD | INV; HDRV(sample) | Windows client; native clients are out of Eulen backend scope (EULEN_BACKEND_ARCHITECTURE.md §1 platform scope) |
| `clients/linux` | 95 | 6,678 | 13 | 1,119 | OOD | INV; HDRV(sample) | Linux client; native clients are out of Eulen backend scope (EULEN_BACKEND_ARCHITECTURE.md §1 platform scope) |
| `clients/chrome-extension` | 58 | 8,909 | 12 | 4,670 | OOD | INV; HDRV(sample) | browser extension; native clients are out of Eulen backend scope (EULEN_BACKEND_ARCHITECTURE.md §1 platform scope) |
| `clients (AGENTS.md, README.md)` | 2 | 111 | 0 | 0 | STRUCT | INV |  |
| `packages/app-icons` | 3 | 425 | 1 | 85 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/assistant-client` | 6 | 453 | 2 | 536 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/avatar-catalog` | 6 | 566 | 0 | 0 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/avatar-manifest` | 8 | 704 | 4 | 748 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/block-volume-bootstrap` | 4 | 509 | 0 | 0 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/ces-client` | 7 | 1,156 | 2 | 816 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/credential-storage` | 5 | 1,005 | 1 | 177 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/design-library` | 133 | 29,454 | 45 | 7,846 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/egress-proxy` | 5 | 804 | 1 | 162 | STRUCT | INV; HDRV(sample) (package.json) | sandbox egress proxy package; R-ssrf |
| `packages/electron-desktop` | 95 | 16,329 | 67 | 20,338 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/electron-utils` | 4 | 435 | 2 | 725 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/environments` | 8 | 504 | 5 | 409 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/gateway-client` | 20 | 5,327 | 13 | 2,625 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/ipc-contract` | 11 | 5,334 | 2 | 358 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/ipc-server-utils` | 7 | 732 | 2 | 480 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/local-mode` | 25 | 5,302 | 21 | 7,137 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/native-sidecar` | 4 | 982 | 1 | 115 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/service-contracts` | 28 | 4,037 | 14 | 2,601 | STRUCT | INV; HDRV(sample) (package.json) | RPC/contract schemas; secret-detection patterns (R-redaction) |
| `packages/slack-text` | 4 | 444 | 3 | 493 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| `packages/twilio-client` | 3 | 217 | 1 | 128 | OOD | INV; HDRV(sample) (package.json) | client/desktop/channel support package |
| **Total assigned** | 9,376 | 1,835,225 | 4,987 | 1,671,437 | | | unassigned files: 0 |

### 3.2 Source 2 and other sources

| Unit | Class | Method | Status |
|---|---|---|---|
| https://www.vellum.ai/ (marketing root) | UNVERIFIED | CONNECT 403 on `www.vellum.ai`, `vellum.ai`, `docs.vellum.ai` (proxy status endpoint, `connect_rejected`); WebFetch ENOTFOUND | No content examined |
| https://www.vellum.ai/docs (documentation site) | STRUCT | Source examined as `clients/docs` (264 source files, 14 test files): README 1-60, route list, search library file list | Live site UNVERIFIED |
| Web search summaries about vellum.ai (standard mode, one query) | UNVERIFIED | Secondary text; lists two conflicting price tables; not used as evidence | Not used |
| Vellum runtime behaviour | UNVERIFIED | Source read only; no Vellum process was run (Bun not used) | Statements about Vellum describe source text |
| Vellum test files (4,987) | UNVERIFIED | Counted by inventory; not read, not run | — |
| Vellum git history | UNVERIFIED | Shallow clone, depth 1 | — |
| `github.com/pgvector/pgvector` tag `v0.8.1` | READ (build only) | Cloned and compiled for the local PostgreSQL 16 (`halfvec` required by the migrations) | environment |
| `github.com/searxng/searxng` commit `b00212a8366131936856b726ed4dd9bd281e4d7e` | R(LICENSE 1-5) | Licence text read | R-search-providers |

### 3.3 Project units examined

| Unit | Method | Used in |
|---|---|---|
| `CLAUDE.md` / `AGENTS.md` (identical) | R full | all |
| `EULEN_BACKEND_ARCHITECTURE.md` | R 1-200, 548-600, 1128-1180, 2270-2334, 3275-3400; section headings; `grep` of cited sections | F1–F6, rejections |
| `EULEN_REPO_RESEARCH_SYNTHESIS.md` | R 1-120 | convention |
| `eulen/inference/client.py` | R full | F3, R-max-tokens-continue |
| `eulen/inference/context.py` | R 1-700 | F1, F2 |
| `eulen/inference/prompt.py` | R 205-216 | F2 |
| `eulen/inference/admission.py` | R 520-575; `grep` | F4 |
| `eulen/chat/turn.py` | R 270-430, 478-525, 700-1395 | F1, F3, F4 |
| `eulen/chat/compaction.py` | R 1-157 | R-compaction-circuit |
| `eulen/chat/titles.py` | R 1-120 | R-title |
| `eulen/chat/models.py` | R 409-540; `grep` | F4 |
| `eulen/chat/router.py` | R 186-215; `grep` routes | R-conversation-search |
| `eulen/memory/service.py` | R 100-330, 470-640 | F1, R-idf, R-anisotropy |
| `eulen/agent/toolloop.py` | R full | F3 |
| `eulen/agent/scheduling.py` | R full | R-scheduling |
| `eulen/agent/tasks.py` | R 100-125, 140-225, 320-340, 420-440, 825-870 | F2 |
| `eulen/agent/deep_research.py` | R 318-420 | rejection triage |
| `eulen/agent/skills.py` | R 1-70 | triage |
| `eulen/retention/copy.py`, `streak.py` | R 1-140; `grep` | F5 |
| `eulen/observability/redaction.py` | R 1-205 | R-redaction |
| `eulen/knowledge/ranking.py`, `external/guard.py` | R 1-80; `grep` | R-ssrf |
| `eulen/knowledge/evaluation/memory.py`, `tools/memory_eval.py`, `tools/retrieval_eval.py`, `tools/scratch.py` | R ranges 1-120, 425-520, 560-700, 770-967 / 1690-1800 / 70-128 / 1-60 | F1, R-anisotropy, R-idf |
| `eval/launch/memory_parameters.json`, `eval/memory/**`, `eval/gold/v2`, `eval/thinking/**`, `eval/economics/**`, `eval/launch/capacity_sim/**` | Parsed by script (structure, then values) | F1–F4, rejections |
| `tests/conftest.py`, `tests/eulen/chat/{conftest,test_routes,test_turn_queue}.py`, `tests/eulen/accounts/test_copy.py`, `tests/eulen/test_package_layout.py` | R ranges | F3, F5, F6 |
| `eulen/chat/conductor.py` | R 1135-1161; `grep` | F3 |
| `eulen/accounts/metering.py`, `eulen/accounts/models.py`, `eulen/data/base.py` | R 195-240 / `grep` line 344 / R 40-100 | F2, F3, F4 |
| `eulen/analytics/streams.py`, `eulen/inference/wire.py`, `eulen/knowledge/passages.py`, `eulen/knowledge/pdfium.py`, `eulen/worker.py` | R 1-60 and 160-200 / `grep` / `grep` / `grep` / R 195-225 | F4, rejections |
| `tools/thinking_effort.py`, `tools/economics_calibration.py` | R 380-435 / `grep` | F1, F4 |
| `config/base.py` | R 330-365; `grep` | F4, R-max-tokens-continue |
| `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`, `.pre-commit-config.yaml`, `OPERATIONS.md` | `grep` plus ranges | F5, F6, rejections |

### 3.4 Executed runs

| Run | Result |
|---|---|
| `uv sync --frozen --all-groups` (Python 3.13.16) | succeeded |
| `python -m tools.retrieval_eval --tier 1` | exit 0; 8 memory cells equal the committed record |
| Memory ranking variants through the product (`service.add`/`service.retrieve`, scratch Postgres) | baseline reproduced exactly; variants in R-idf and R-anisotropy |
| Corpus vector-only nDCG@8 on `eval/gold/v2` | baseline 0.8431 / 0.8579 reproduced exactly |
| Region B stability and prefix-cache simulation with `context.assemble` | F1 proof |
| Scratch pytest on detached `origin/main` worktree (empty stream; `length` stop) | F3 proof; R-max-tokens-continue |
| `context.assemble` date scan; deadline-prep prompt format | F2 proof |
| `babel` plural categories; `STREAK_MILESTONE` format | F5 proof |
| `vulture` 2.16 on `eulen config tools`; `deptry` | F6 proof; R-deptry |
| `ruff check .`, `ruff format --check .` | pass |

