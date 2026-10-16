# Harbor evaluation

| Item | Value |
|---|---|
| Sources | `https://github.com/harbor-framework/harbor`; `https://www.harborframework.com/` |
| Harbor revision examined | `19312fec79de0e624411d2e18d3225dc81a94c0e` (shallow clone of the default branch; committed 2026-10-15 17:13:25 -0700), `harbor` 0.24.0, licence Apache-2.0 (`LICENSE`, `pyproject.toml`) |
| Harbor files | 3,525 tracked; 1,534 Python files, all parsed with `ast`; 3,429 text files swept; 96 binary or oversized files enumerated only |
| Website | The live host could not be reached (R23). Its source is in the repository: `docs/` (landing page) and `docs-mintlify/` (documentation, published at `docs.harborframework.com`); both were examined |
| Eulen revision | `6e97525fdd88f49730d69082d7fad23a363eec60` (`origin/main` at fetch time, 2026-10-16) |
| Declared runtime | Python 3.13 (`.python-version`, `requires-python = ">=3.13,<3.14"`); dependencies from `uv.lock` (`uv sync --frozen`), uv 0.11.32 locally against 0.11.21 in CI |
| Execution environment | Linux, 4 cores, 15 GB; Python 3.13.16; PostgreSQL 16.15 with pgvector 0.8.7 built from tag `v0.8.7`; Redis on loopback; no object storage; `ingest` dependency group not installed |
| Date | 2026-10-16 |
| Method codes | `enumerated` (`git ls-files`); `indexed` (AST docstring, classes, functions; line counts); `swept` (16 topic regular expressions over every text file: arabic, citation, doc_ingest, retrieval, resilience, idempotency, redaction, prefix_cache, streaming, statistics, memory, judge, property_testing, parallel_tests, billing, i18n); `read` (lines named); `executed` (command run, output recorded) |

Result: 3 findings, 27 rejected items.

## 1. Findings

Three findings were proven. None conflicts with a `[DECIDED]` item; none closes an `[OPEN]` item. Licence check per `EULEN_BACKEND_ARCHITECTURE.md` §28 ("every dependency added after this document is written carries a licence check"): pytest-xdist 3.8.0 MIT, execnet 2.1.2 MIT, pytest-cov 7.1.0 MIT, hypothesis 6.170.0 MPL-2.0, sortedcontainers 2.4.0 Apache-2.0 (licence fields read from the installed distributions' `METADATA`). All five are development-group dependencies; none is imported by a process role. MPL-2.0 is file-level; no hypothesis file is modified or redistributed. §28 excludes AGPL, SSPL and proprietary services; none of the five is in that class.

### F1. Parallel test execution (pytest-xdist) for the CI test step

| Field | Content |
|---|---|
| What is useful | Running the pytest suite across worker processes with work stealing: `-n N --dist worksteal` |
| Where in the source | `.github/workflows/pytest.yml:38` (`-m "not runtime" -n 2 --dist worksteal`), `:48` (`-n 4 --dist worksteal`), `:134` (`-n 4 --dist load`); dev dependencies `pyproject.toml:157-158` (`pytest-cov>=7.0.0`, `pytest-xdist>=3.8.0`); URL `https://github.com/harbor-framework/harbor` at commit `19312fec79de0e624411d2e18d3225dc81a94c0e` |
| Why | The Eulen CI test step is one process (`.github/workflows/ci.yml:296`, `uv run --frozen coverage run -m pytest -r s $SELECTED_TESTS`). On the CI runner the `pytest` step took 56 min 26 s (run 38787181826, 18:43:20 to 19:39:46 UTC) and 57 min 8 s (run 38808243851, 21:23:09 to 22:20:17 UTC); the Test job is bounded at 90 minutes (`ci.yml:169`); run 38817238876 was cancelled at that bound (22:27:33 to 00:05:07 UTC) and the commit message on run 38828151022 records "the full suite takes ~57 min on a normal runner" and that one runner was "about twice as slow". The ci.yml header still states "the other thirty minutes" (`ci.yml:52`). |
| How | Add `pytest-xdist` (pulls `execnet`) and `pytest-cov` to the `dev` group; invoke pytest with `-n` and `--dist worksteal`; collect coverage through `pytest-cov` reading the repository's existing `[tool.coverage.run]` section so `branch = true` and `concurrency = ["thread", "greenlet"]` (`pyproject.toml:706-739`) apply in every worker. |
| Proof: wall-clock | Same machine (4 cores), same Python 3.13.16, same locked dependencies, same 6,951 collected tests (5 files ignored identically in every run for missing `ingest`-group modules), PostgreSQL 16.15 with pgvector 0.8.7 and Redis on loopback, no object storage: serial `pytest` 2,082.0 s (2,093.4 s measured around the process); `-n 4 --dist worksteal` 559.3 s (565.6 s around the process): 3.70x on process wall-clock. `-n 2 --dist worksteal` 1,047.2 s (1,053.0 s around the process): 1.99x. Pytest-reported times: 2,082.02 s, 559.25 s, 1,047.17 s. |
| Proof: equivalence | JUnit comparison of the serial run against the `-n 4` run and against the `-n 2` run, per test id: 6,951 ids in each; 0 differences in outcome in either comparison; every run: 6,743 passed, 120 failed, 88 skipped. The 120 failures are identical across the runs and come from the uninstalled `ingest` group (49 `ModuleNotFoundError: pypdf`, 5 `docling_parse`, the rest ingestion-route consequences). |
| Proof: isolation traced | Database: the session fixture creates a database named `eulen_test_<uuid4 hex>` per process (`tests/conftest.py:181-196`), so each xdist worker gets its own migrated database. Redis: the fixture "namespaces keys per test by the tests themselves, and nothing here flushes" (`tests/conftest.py:322-326`); `grep` for `FLUSHDB`/`flushall` in `tests` and `eulen` finds only comments. Hard-coded ports found by `grep` in `tests`: URL literals (`tests/eulen/knowledge/external/test_guard.py:132`, `tests/vendors/supabase_auth/test_rotation.py:685`) and Docker-based vendor tests (`tests/vendors/supabase_auth`, 8443, 8025, 8081); the parallel runs produced no outcome change. Per-test durations were stable under parallelism (slowest test 176.5 s serial, 175.1 s at `-n 4`). |
| Proof: coverage | Subset `tests/eulen/accounts tests/eulen/inference tests/eulen/memory tests/eulen/security tests/eulen/observability` (1,604 passed, 9 skipped in each run). Serial: `coverage run -m pytest`, 307.3 s. Parallel: `pytest --cov --cov-config=pyproject.toml -n 4 --dist worksteal`, 120.7 s (2.55x). `coverage report --precision=2` on each data file: identical `TOTAL` (45,995 statements, 28,322 missed, 9,702 branches, 179 partial, 33.70%) and a line-for-line identical 380-line per-file table (`diff` produced 0 lines). The 95% floor (`pyproject.toml:748`) was not evaluated on a parallel full-suite run. |
| Lower bound observed | The slowest single test takes 176.5 s (`tests/tools/test_free_stack_core_s2_evidence.py::test_the_committed_topology_decision_is_what_the_committed_evidence_gives`); the three slowest tests total 396.4 s of 2,068.9 s summed test time (19.2%). |
| Target point | `.github/workflows/ci.yml:296` (command); `pyproject.toml:367-380` (`dev` group); `pyproject.toml:697-704` (`[tool.pytest.ini_options]`); `pyproject.toml:706-739` (`[tool.coverage.run]`); `uv.lock` (resolved by `uv lock` on a scratch copy: adds `execnet` 2.1.2, `pytest-xdist` 3.8.0, `pytest-cov` 7.1.0; no existing locked version changes). |
| Adoption type | Package (pytest-xdist, pytest-cov; MIT) plus an enhancement to one CI command. |
| Unverified | The core count of the `namespace-profile-eulen` runner is not readable from this environment; the PostgreSQL major version in CI is 18 (`ci.yml:175`) against 16 here; object-storage, diagram-browser and live-provider tests did not run here (88 skipped, same set in every run); a Postgres `max_connections` ceiling under N workers was not stressed beyond 4 workers on one local server. |

### F2. Property-based generation (hypothesis) for the §29.2 context-assembler property test

| Field | Content |
|---|---|
| What is useful | Generated inputs with shrinking, in place of a hand-listed set of cases, for an invariant stated as a property |
| Where in the source | Dev dependency `pyproject.toml:161` (`hypothesis>=6.155.0`); use at `tests/unit/agents/installed/test_claude_code_trajectory.py:938-975` (`@given(payload=st.text(max_size=2000))`, `max_examples=2000`, docstring: "Catches inputs the parametrised enumeration above can't anticipate") |
| Why | `EULEN_BACKEND_ARCHITECTURE.md:2473` lists the "Context assembler property test" as a test that is not optional. Its implementation is six fixed inputs (`tests/eulen/inference/test_context.py:87-103`, `ADVERSARIAL`) asserted for two invariants (`:105-126`); no input is generated. Single-line boundary mutants of `eulen/inference/context.py`, applied to a scratch copy (the repository is untouched), show which mutants each approach detects. |
| How | Add `hypothesis` to the `dev` group; express `Profile`, memories, history, summary, catalog message, turn content and budget (floor plus a signed slack) as strategies; assert: `ContextTooLargeError` only when its `required` exceeds the budget; `messages[0]` equals `region_a(language)`; `messages[-1]` equals the current turn; `estimated_tokens <= budget`. |
| Proof | Mutants (location in `eulen/inference/context.py`): M1 delete `state.spent += catalog_cost` (`:531`); M4 `floor > budget` becomes `floor > budget + 100` (`:616`); M5 region-B fit comparison `<= remaining` becomes `<= remaining + 50` (`_fit_region_b`); M6 passage fit `<= remaining + 50` (`_fit_grounding`); M7 history fit `> remaining` becomes `> remaining + 50` (`_fit_history`). Existing tests (`test_context.py`, `test_context_budgets.py`, `test_prompt.py`, 75 tests): M1 survived, M4 survived, M5 killed, M6 killed, M7 killed. Hypothesis probe (1,500 derandomised examples, strategies without a grounding callable): M1 killed (`estimated 603 > budget 598`), M4 killed (`593 > 592`), M5 killed (`623 > 593`), M6 survived, M7 killed (`598 > 593`). Existing tests kill 3 of 5; the probe kills 4 of 5; together 5 of 5. On the unmutated tree the probe finds no counterexample in 1,500 examples (14.3 s) or in 10,000 examples (83.6 s). A wider selection (`tests/eulen/inference`, `tests/eulen/chat`, `tests/eulen/knowledge/test_routing.py`, `tests/eulen/analytics/test_account_export.py`, `tests/tools/test_layout_ab.py`, `tests/tools/test_memory_parameters.py`; 36 failed, 590 passed, 22 skipped on the unmutated copy because of the uninstalled `ingest` group) returned the identical counts under M1 and under M4: both survived. |
| Target point | `tests/eulen/inference/test_context.py:87-126` (the `ADVERSARIAL` block and its two tests); `pyproject.toml:367-380` (`dev` group); `uv.lock` (adds `hypothesis` 6.170.0 and `sortedcontainers` 2.4.0; no existing locked version changes); row text at `EULEN_BACKEND_ARCHITECTURE.md:2473`. |
| Adoption type | Package (hypothesis; MPL-2.0; dev group only). The tests themselves are written natively against `assemble`. |
| Unverified | Mutants were hand-written (5); the 36 baseline failures in the wide selection include tests that need the `ingest` group; whether any of them kills M1 or M4 was not determined. |

### F3. Slowest-test reporting in the CI pytest step (`--durations`)

| Field | Content |
|---|---|
| What is useful | Printing the N slowest test phases at the end of the run |
| Where in the source | `.github/workflows/pytest.yml:41,50,137,183` (`--durations=25`) with `--junitxml=junit.xml` |
| Why | The CI pytest command (`ci.yml:296`) prints no durations, and the per-test ceiling is `timeout = 300` (`pyproject.toml:704`). Executed serial run (`--durations=40`): sum of per-test time 2,068.9 s of 2,082.0 s wall; slowest test 176.5 s (58.8% of the ceiling); the 3 slowest tests are 19.2% of summed time, the 10 slowest 29.5%, the 40 slowest 47.5%; by module, `tests/tools/test_free_stack_report.py` 255.9 s, `test_free_stack_core_s2_evidence.py` 239.0 s, `tests/eulen/workspace/test_diagrams.py` 155.1 s, `tests/tools/test_memory_record.py` 148.9 s, `test_free_stack_v2_evidence.py` 113.6 s. Five modules are 44.1% of summed time. |
| How | Append `--durations=N` to the pytest invocation; the existing `-r s` stays. |
| Proof | Output of the executed serial run above; the table printed by the `-n 4` run shows the same three slowest tests at 175.1 s, 149.3 s and 76.4 s. |
| Target point | `.github/workflows/ci.yml:296` |
| Adoption type | Enhancement (one flag; no dependency). |
| Unverified | Durations on the CI runner were not read; step-level timings only were read from the Actions API. |

## 2. Rejected

Format per item: source location, proof of rejection, conflict with a decision where one exists. "Eulen decision" cites `EULEN_BACKEND_ARCHITECTURE.md` section numbers. `[ARCHITECTURE]`-tagged items are settled records in §32; none of the rejections below reopens a `[DECIDED]` item or closes an `[OPEN]` one (§33.1 and §33.2 carry no unresolved item in this domain).

### R1. `harbor-rewardkit` 0.2.3 (verifier and LLM-judge package)
- Source: `packages/rewardkit/` (`pyproject.toml:21-23`, `src/rewardkit/judges.py:578,580`, `README.md`).
- Proof: rewardkit declares `litellm>=1.83` as its only hard dependency and sends every judge call through `litellm.acompletion` with a request dict it builds itself (`judges.py:566-574`); `litellm` appears in neither `pyproject.toml` nor `uv.lock` of this repository (`grep -c litellm` = 0 in both). `uv pip install --dry-run harbor-rewardkit` into the locked Eulen environment (Python 3.13.16) resolves 59 packages, installs 14 and replaces `pyyaml` 6.0.2 with 6.0.3. The judge request carries no `purpose` tag and no transport header (§9.3 mandatory rules, `EULEN_BACKEND_ARCHITECTURE.md:648`), and credentials resolve through litellm environment lookups rather than a per-request reference (`judges.py:44-84`). Features Eulen's judge harness already holds natively: blinded opaque item ids and a recorded-seed shuffle (`tools/thinking_judge.py:15-18,462-470`), null-dimension renormalisation (`tools/thinking_judge.py:141-143,325`), per-reply spend filing under §18.9 Group D (`tools/thinking_judge.py:483,510`). rewardkit's own test suite on Python 3.13.16: 971 passed, 16 failed, 12 skipped (13 failures in `tests/unit/test_judges.py::TestJevJudge` with `ModuleNotFoundError: typesafe_sdk`, an optional extra not installed; 3 failures in `reasoning_effort` validation tests — `test_models.py` 1, `test_runner.py` 2 — of which the one inspected fails with `DID NOT RAISE ValueError` under litellm 1.105.1, the other two not inspected).
- Conflict: §9.3 (every request carries `purpose`; credentials per request from a reference) and §32.9 (`litellm` ruled out as the only inference layer).

### R2. `harbor-atif2otel` 0.1.1 (ATIF to OpenTelemetry converter)
- Source: `packages/harbor-atif2otel/src/harbor_atif2otel/convert.py`, `export.py`, `uploaders/mlflow_protobuf.py`.
- Proof: input is an ATIF trajectory file. `grep -rniE "opentelemetry|\botel\b|langsmith|langfuse|\bATIF\b"` over `eulen tools tests config vendors economics` (`*.py`, `*.toml`) returns 0 matches; `grep -rniE trajector` over the same tree returns 0 matches. Eulen's telemetry is Sentry (`pyproject.toml:11`) and Tinybird (`eulen/analytics/tinybird.py`). `uv pip install --dry-run harbor-atif2otel` adds `opentelemetry-proto` 1.45.1 and `protobuf` 7.36.2. `packages/harbor-atif2otel/tests` is not collectable without `harbor` installed (`ModuleNotFoundError: harbor`, executed).

### R3. `harbor-langsmith` (LangSmith plugin)
- Source: `packages/harbor-langsmith/src/harbor_langsmith/plugin.py`, `nesting.py`.
- Proof: LangSmith is absent from Eulen (same grep as R2: 0 matches); the plugin consumes Harbor job and trial objects.

### R4. ATIF trajectory format, validator and models
- Source: `rfcs/0001-trajectory-format.md` (sections I-VII), `src/harbor/models/trajectories/*.py`, `src/harbor/utils/trajectory_validator.py`.
- Proof: Eulen produces no step-level agent trajectory and has no consumer of one; per-run records are `deep_research_runs`, `council_takes`, `task_runs` (`eulen/agent/models.py:98,226,360`) and per-call rows in the cost ledger. Section VII "Context Management Convention" (`rfcs/0001-trajectory-format.md:627-672`) describes a `replace` boundary in which a compaction observation replaces prior context; Eulen records `dropped_history_messages`, `dropped_memories`, `dropped_passages` on the assembly (`eulen/inference/context.py:336-338`) and §8.6 forbids a summary standing in for prior summaries.

### R5. `harbor` 0.24.0 as a whole (CLI, job runner, registry client)
- Source: `pyproject.toml:1-48`, `src/harbor/cli/main.py`, `src/harbor/job.py`.
- Proof: `uv pip install --dry-run harbor` into the locked Eulen environment resolves 90 packages and installs 28, including `supabase` 2.33.0 with `storage3`, `postgrest`, `realtime`, `supabase-auth`, `supabase-functions`, `litellm` 1.105.1 and `tokenizers` 0.23.3; it replaces `pyyaml` 6.0.2 with 6.0.3 and downgrades `websockets` 16.1.1 to 15.0.1. Harbor's tasks are sandboxed terminal tasks (README.md BibTeX title "A framework for evaluating and optimizing agents and models in container environments"); Eulen's product is an HTTP service with no task-container workload (R9).
- Conflict: §32.3 rules out `supabase-py` as a second data-access path; §32.9 as in R1.

### R6. `harbor.llms` LiteLLM layer
- Source: `src/harbor/llms/lite_llm.py`, `litellm_config.py`, `chat.py`, `base.py:1-78`, `utils.py:1-188`.
- Proof: wraps `litellm`; `base.py` defines `ContextLengthExceededError` and `OutputLengthExceededError`, which `eulen/inference/client.py` already classifies in its own failure taxonomy (module docstring `client.py:1-9`); `utils.py::add_anthropic_caching` targets Anthropic `cache_control` blocks (max 4) and the served route is not Anthropic (§9.1); `validate_hosted_vllm_model_config` targets `hosted_vllm/` model names.
- Conflict: §32.9.

### R7. Terminus-2 three-step context summarisation and computer-1 compaction
- Source: `src/harbor/agents/terminus_2/terminus_2.py:774` (`_unwind_messages_to_free_tokens`), `:946-1160` (`_summarize`), `:1162` (`_check_proactive_summarization`); `src/harbor/agents/computer_1/compaction.py:1-40`.
- Proof: `_summarize` issues three model calls (summary, questions, answers; `terminus_2.py:1031,1065,1129`). Step 2 sends `message_history=[]` (`:1067`) and step 3 sends a history that ends with the step-1 prompt and reply (`:1131`), so neither replays the unchanged prefix; after step 3 the chat is replaced by `[system, question_prompt containing the step-1 summary, model_questions]` (`:1144-1148`), so the next `_summarize` call operates on a chat whose content is a summary. `eulen/chat/compaction.py:1-30` states the opposite structure: one trailing appended message, replay of the unchanged prefix, and no function that accepts a previous summary. computer-1's compactor is image-aware (flat 1,300 tokens per screenshot, `compaction.py:34`); Eulen's assembler has no screenshot content.
- Conflict: §8.6 rules 1 and 2 and §32.31 (merge, never copy forward), §32.32 (auxiliary calls append).

### R8. `dspy_rlm` agent (`dspy.RLM` recursive language model)
- Source: `src/harbor/agents/dspy_rlm.py:1-60`.
- Proof: the module imports `dspy` at agent run time (`_require_dspy`) and executes model-written Python in a sandboxed REPL bridged to a Harbor environment; `.github/workflows/pytest.yml` installs Deno for it.
- Conflict: §32.35 (`dspy` is an offline compiler, never a runtime dependency).

### R9. Sandbox environments (`src/harbor/environments/*`, `src/harbor/exec/*`)
- Source: 36 top-level provider modules plus `docker/`, `daytona/`, `sbx/`, `vercel/`, `singularity/`, `hyperbrowser/` subpackages (`src/harbor/environments/`).
- Proof: Eulen executes no user or model code. `grep -rniE "sandbox|daytona|\be2b\b|code.interpreter|run_code|subprocess|docker" eulen --include=*.py` outside migrations returns two matches, both comments (`eulen/workspace/diagrams.py:619`, `eulen/inference/client.py:519`).

### R10. Installed CLI-agent wrappers, ACP bridge, `skills/`
- Source: `src/harbor/agents/installed/*` (58 tracked files), `src/harbor/bridges/acp.py`, `src/harbor/agents/protocols/acp.py`, `skills/*`.
- Proof: wrappers install and drive third-party coding CLIs inside a container; Eulen invokes none (R9 grep). `skills/` holds Claude Code skills that operate Harbor (`create-task`, `create-adapter`, `harbor-exec`, `publish`, `rewardkit`, `upload-parity-experiments`); Eulen's `eulen/agent/skills.py` implements end-user study skills, a different object.

### R11. Trial and job orchestration (queue, retries, error policy, job lock, regrade)
- Source: `src/harbor/trial/queue.py:1-260`, `src/harbor/models/trial/error_policy.py:1-142`, `src/harbor/models/job/lock.py`, `src/harbor/trial/regrade.py`, `docs-mintlify/jobs/error-classification.mdx`.
- Proof: `TrialQueue` bounds concurrency with an in-process `asyncio.Semaphore` (`queue.py:45`); Eulen's bound is held in Redis as expiring leases with priority aging (`eulen/inference/admission.py:1-30`) because `api` scales horizontally. `error_policy.py` maps exception names to retry/grade/reward-valid; Eulen's evaluation tooling already keeps failed rows out of the scored set and deduplicates retries (`tools/thinking_effort.py:448-503`, `tools/thinking_judge.py` `EXIT_INCOMPLETE`). Regrade re-runs a verifier on recorded trial directories; Eulen's judgments are already files separate from runs (`eval/thinking/runs/`, `eval/thinking/judgments/`) with `--resume`.
- Conflict: §20 and §32.59 (admission is Redis-held, priority-aged).

### R12. Simulated users (RFC 0002, `trial/simulated_user.py`)
- Source: `rfcs/0002-simulated-users.md`, `src/harbor/trial/simulated_user.py:1-151`, `docs-mintlify/jobs/simulate-a-user.mdx`.
- Proof: the mechanism is a second Harbor agent that talks to the evaluated agent through an ACP host process inside one container (RFC sections II-V). Eulen's chat surface is an authenticated HTTP/SSE API (`eulen/chat/router.py`); no ACP endpoint exists. Running a simulated student against Eulen needs the credential of the provider Eulen serves; the environment of this session holds none for DeepInfra, Brave or Tavily, and `api.deepinfra.com` is unreachable (curl status 000), so no value could be demonstrated.

### R13. Benchmark adapters and datasets (85 adapter directories, `registry.json`, 80 registry entries)
- Source: `adapters/*`, `registry.json`.
- Proof: each adapter converts an upstream benchmark into Harbor container tasks that run under the Harbor runtime (R5, R9). Arabic occurs in one adapter: `adapters/mmmlu` (AR-XY, `src/mmmlu/adapter.py:47`); `adapters/widesearch` is English plus Chinese; `adapters/locomo` is English. `huggingface.co` is unreachable from this environment (curl status 000), so no dataset could be downloaded or inspected, and no credential for the provider Eulen serves exists in this session to score a single item (R12). The memory write path accepts only the student's authored turns (§11.8, `EULEN_BACKEND_ARCHITECTURE.md:1238`), a different contract from LoCoMo's two-speaker QA over a full transcript (`adapters/locomo/README.md`).

### R14. Harbor Hub, hosted jobs, registry, auth, upload, download, publisher, db
- Source: `src/harbor/hub/`, `hosted/`, `auth/`, `db/`, `upload/`, `download/`, `publisher/`, `registry/`, `tasks/client.py`.
- Proof: all modules are clients of Harbor's Supabase-backed hosted service (`auth/oauth.py` GitHub OAuth against Supabase GoTrue; `db/client.py` "Consolidated registry database operations"). Eulen publishes no datasets or job results to a third party; `eval/` content is committed to this repository. The hosted service could not be exercised live: `harborframework.com` is blocked by the environment proxy (R23).

### R15. Results viewer (`src/harbor/viewer`, `apps/viewer`)
- Proof: `src/harbor/viewer/server.py` (2,895 lines) and `scanner.py` read Harbor job directories (`result.json`, `agent/trajectory.json`); Eulen's evaluation output is JSONL under `eval/` with different schemas.

### R16. Harbor usage telemetry
- Source: `src/harbor/telemetry.py:1-45`, `docs-mintlify/telemetry/telemetry.mdx`.
- Proof: sends `harbor.command_finished` and `harbor.job_finished` events to PostHog (`telemetry.py:42-43`); relevant only to Harbor's own installation.

### R17. `harbor analyze` and `harbor check` (LLM review of trials and tasks)
- Source: `src/harbor/analyze/models.py:1-135`, `prompts/analyze-rubric.toml`, `prompts/analyze.txt`.
- Proof: criteria are `reward_hacking` and `task_specification` over Harbor trial directories (`result.json`, `agent/trajectory.json`, `verifier/test-stdout.txt`); Eulen has no object of that shape (R4).

### R18. Resumable TUS upload
- Source: `src/harbor/storage/resumable.py:1-250`.
- Proof: implements the TUS protocol against Supabase Storage with Supabase JWT rotation (`resumable.py:29-83`); Eulen's object storage is S3-compatible `boto3` on a private bucket with content-addressed keys and presigned reads (`eulen/data/objects.py:1-25`, §4.3, §32.5, §32.67).
- Conflict: §32.67 (no exclusive hosting dependency).

### R19. `prompt_cache_key`, Anthropic `cache_control`, `session_id_headers`
- Source: `src/harbor/agents/computer_1/providers/base.py:70-84`, `src/harbor/llms/utils.py:11-82`, `src/harbor/agents/session_id_headers.py:1-22`.
- Proof: `prompt_cache_key` is documented in its own docstring as an OpenAI routing key ("Anthropic and Gemini ignore the parameter"); acceptance by the served DeepInfra route could not be tested (`api.deepinfra.com` unreachable, no credential). Eulen's measured cache behaviour is already recorded without it: grounded turns 9.6% cached before the passage reorder (`eulen/inference/context.py` module docstring, `eval/economics/REPORT.md`), Council fan-out 62.4% cached against 0% (`eval/launch/prefix_cache.json`, §32.32). `session_id_headers.py` only validates user-supplied header names.

### R20. `pass@k` and metrics
- Source: `src/harbor/utils/pass_at_k.py:1-94`, `src/harbor/metrics/*`.
- Proof: the estimator applies to binary 0/1 per-task rewards (`pass_at_k.py:44-51` returns `{}` for any other reward). Eulen's measures are continuous or rank-based (`recall@k`, `nDCG@k`, 0-4 rubric composites, intervals in `tools/free_stack_stats.py`); `grep -rn "pass@k|pass_at_k"` over `eulen tools tests` returns 0 matches.

### R21. `ty` type checker (and `[tool.ty]` configuration)
- Source: `pyproject.toml:160` (`ty>=0.0.49`), `[tool.ty.*]`, `.github/workflows/ty.yml`.
- Proof: executed on this repository's tree in the locked environment: `ty` 0.0.88 `check config eulen tests tools vendors` finished in 8.2 s with 413 diagnostics (372 errors; 253 `invalid-argument-type`, 54 `unresolved-import`, 36 `unresolved-attribute`); `mypy` 2.3.1 with the repository's `strict = true` configuration (no incremental, no cache) finished in 50.4 s with 40 errors, 39 of them `import-not-found` for packages of the uninstalled `ingest` group. The two tools disagree on the same tree, and the repository gate is `mypy --strict`.
- Conflict: §32.2 and §29.1 (`mypy --strict`; non-strict checking ruled out).

### R22. Workflow-level `permissions: contents: read`
- Source: `.github/workflows/pytest.yml:10-11`, `ty.yml:10-11`.
- Proof: none of the seven Eulen workflows declares a top-level `permissions:` block (grep over `.github/workflows/*.yml`); the repository-level default token scope is a GitHub setting that cannot be read from this environment, so the effective permission of those jobs could not be established.

### R23. `harborframework.com` live site and `docs.harborframework.com`
- Proof: `WebFetch` failed with `getaddrinfo ENOTFOUND www.harborframework.com`; `curl` to `https://harborframework.com/`, `https://www.harborframework.com/` and `https://harborframework.com/docs` returned `CONNECT tunnel failed, response 403` from the environment proxy. The site's source was examined instead: `docs/src/app/(home)/page.tsx` (landing page, positioning text only, no technical claim), `docs/README.md` (documentation is published from `docs-mintlify`), and all of `docs-mintlify/`. Live behaviour of the site and the hosted service is unverified.

### R24. CI concurrency cancellation
- Source: `.github/workflows/pytest.yml:13-15`, `ty.yml:13-15`.
- Proof: `.github/workflows/ci.yml:111-113` already declares `concurrency` with `cancel-in-progress: true`.

### R25. Record/replay golden tests (`tests/golden/terminus_2`)
- Proof: Eulen records provider responses at the transport layer (`tools/clients.py:1-14`, `tests/tools/recorded.py`, `eulen/inference/client.py:515-522`, §29.3).

### R26. Dataset-supplied canary strings (`strip_canary`)
- Source: `src/harbor/models/task/task.py` `strip_canary`, `tests/unit/test_strip_canary.py`.
- Proof: strips canary marker lines from task instructions before an agent sees them; Eulen's gold sets are committed to a private repository and no task instruction is read from a third-party dataset (R13).

### R27. `uv sync --locked` as the install flag
- Source: `.github/workflows/pytest.yml:33,105,174`, `.github/workflows/ty.yml:29`.
- Proof: the repository's CI already contains a lockfile check, `uv lock --check`, as the first step of the Build job (`.github/workflows/ci.yml:706-707`). Executed on a scratch copy whose `pyproject.toml` is ahead of `uv.lock` (one added dependency): `uv sync --frozen --dry-run` exited 0, `uv sync --locked --dry-run` exited 1, `uv lock --check` exited 1; on the unmodified repository `uv lock --check` exits 0. The only difference `--locked` would make is where a stale lockfile is reported (install step of the Lint job instead of the Build job, which `needs: test` and was skipped in both full-gate runs inspected, 38787181826 and 38808243851). The chain order lint → type-check → test → build is recorded in `ci.yml:1-6` and §29.1. The frequency of stale-lockfile failures in the CI history was not established, so no gain could be quantified.

## 3. Coverage ledger

### 3.1 Harbor units (178 units partitioning all 3,525 tracked files)

Columns: tracked files; Python files; total lines of text files; number of files in the unit hit by each sweep topic; classification; read depth; reference to a finding (F) or rejected item (R). `indexed` units were not read line by line. Sweep hits are matches of the topic expressions listed in the header and include incidental matches (for example the word "citation" in a README citation section).

| Unit | Files | Python | Lines | Sweep topics (files hit) | Classification | Read depth | Ref |
|---|---:|---:|---:|---|---|---|---|
| `.github` | 17 | 0 | 1741 | citation 2, i18n 1, judge 1, parallel_tests 1, statistics 1 | Finding source | pytest.yml, ty.yml, nightly.yml full; remaining workflows indexed | F1, F3, R21, R22, R24, R27 |
| `adapters/(root files)` | 3 | 0 | 1578 | i18n 1, judge 1, property_testing 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/aa-lcr` | 16 | 3 | 1039 | citation 1, judge 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/abc-bench` | 17 | 3 | 1073 | citation 3, retrieval 1, statistics 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/ace-bench` | 11 | 2 | 1206 | citation 1, judge 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/adebench` | 23 | 3 | 1571 | citation 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/aider_polyglot` | 14 | 4 | 1933 | citation 1, retrieval 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/aime` | 13 | 4 | 647 | citation 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/algotune` | 17 | 7 | 2519 | citation 1, retrieval 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/arc_agi_2` | 16 | 5 | 2751 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/autocodebench` | 13 | 3 | 2641 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/bfcl` | 17 | 4 | 2333 | citation 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/bigcodebench_hard` | 15 | 4 | 5072 | citation 1, retrieval 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/bird_bench` | 24 (1 enumerated-only) | 8 | 6029 | citation 1, i18n 2, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/bixbench` | 31 | 12 | 3753 | citation 1, judge 1, resilience 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/clbench` | 18 | 5 | 1555 | citation 1, judge 6, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/codepde` | 15 | 4 | 1386 | citation 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/compilebench` | 10 | 3 | 615 | - | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/cooperbench` | 26 (1 enumerated-only) | 5 | 4065 | citation 1, prefix_cache 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/crmarena` | 15 | 6 | 2777 | citation 1, judge 2, prefix_cache 1, property_testing 5, resilience 1, retrieval 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/crustbench` | 11 | 2 | 1551 | arabic 1, citation 1, i18n 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/cybergym` | 20 (4 enumerated-only) | 4 | 2382 | citation 1, property_testing 8, retrieval 2, statistics 5 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/dabstep` | 14 | 4 | 1168 | citation 1, property_testing 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/dacode` | 51 (1 enumerated-only) | 33 | 6901 | citation 1, property_testing 5, statistics 4 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/deepsynth` | 16 | 4 | 2273 | citation 1, judge 4, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/deveval` | 19 | 2 | 1860 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/devopsgym` | 11 | 2 | 1732 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/ds1000` | 12 | 3 | 995 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/evoeval` | 14 | 5 | 1150 | citation 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/featbench` | 16 | 4 | 2929 | citation 1, parallel_tests 1, property_testing 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/featurebench` | 20 | 2 | 1943 | citation 1, property_testing 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/financeagent` | 20 | 9 | 2308 | citation 1, judge 5, resilience 4, retrieval 6, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/frontier-cs-algorithm` | 18 | 6 | 1775 | citation 1, retrieval 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/gaia` | 11 | 2 | 929 | citation 1, retrieval 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/gaia2` | 24 | 8 | 3521 | citation 1, judge 2, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/gdb` | 16 | 4 | 3447 | citation 1, doc_ingest 2, retrieval 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/gpqa-diamond` | 11 | 2 | 546 | citation 1, retrieval 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/gso` | 13 | 4 | 1073 | citation 1, property_testing 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/hle` | 18 | 5 | 1831 | citation 1, judge 4, resilience 1, statistics 5 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/humanevalfix` | 11 | 2 | 829 | citation 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/ineqmath` | 16 | 4 | 1293 | citation 1, judge 2, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/kramabench` | 23 | 6 | 2516 | citation 1, doc_ingest 1, judge 1, statistics 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/kumo` | 19 | 6 | 2384 | citation 1, prefix_cache 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/labbench` | 13 | 3 | 1084 | citation 1, retrieval 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/lawbench` | 13 | 3 | 1060 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/livecodebench` | 13 | 4 | 1779 | citation 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/llmsr_bench` | 34 | 24 | 6628 | citation 1, property_testing 2, statistics 4 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/locomo` | 17 | 5 | 1005 | citation 1, i18n 1, resilience 1 | Rejected (benchmark data) | README partial; adapter.py line 47 (mmmlu) | R13 |
| `adapters/medagentbench` | 21 | 10 | 2781 | citation 1, prefix_cache 1, resilience 1, retrieval 2, statistics 4 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/ml_dev_bench` | 20 (1 enumerated-only) | 5 | 4695 | citation 1, statistics 1, streaming 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/mlgym-bench` | 17 | 4 | 4889 | citation 1, statistics 1, streaming 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/mmau` | 18 | 5 | 22712 | citation 1, property_testing 1, retrieval 1, statistics 1, streaming 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/mmmlu` | 14 | 3 | 1441 | arabic 3, citation 1, i18n 1 | Rejected (benchmark data) | README partial; adapter.py line 47 (mmmlu) | R13 |
| `adapters/multi-swe-bench` | 16 | 5 | 4710 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/omnimath` | 15 | 4 | 2573 | citation 1, judge 4 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/osworld` | 64 | 45 | 19532 | citation 1, doc_ingest 6, i18n 1, idempotency 2, prefix_cache 1, property_testing 6, resilience 2, retrieval 2, statistics 6 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/pixiu` | 19 | 8 | 8688 | citation 1, retrieval 1, statistics 4 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/programbench` | 34 | 8 | 8080 | citation 1, doc_ingest 1, idempotency 1, parallel_tests 4, redaction 6, statistics 5 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/qcircuitbench` | 15 | 3 | 1538 | citation 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/quixbugs` | 16 (2 enumerated-only) | 5 | 1501 | citation 1, doc_ingest 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/reasoning-gym` | 17 | 5 | 2508 | citation 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/refav` | 25 | 11 | 7495 | billing 1, citation 1, doc_ingest 1, i18n 1, statistics 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/replicationbench` | 19 | 5 | 1635 | citation 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/research-code-bench` | 12 | 3 | 1928 | citation 1, retrieval 1, statistics 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/rexbench` | 15 | 3 | 942 | citation 1, i18n 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/satbench` | 16 | 4 | 2376 | citation 1, doc_ingest 1, i18n 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/scicode` | 15 | 6 | 1574 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/scienceagentbench` | 20 | 8 | 4157 | citation 1, judge 2, resilience 1, retrieval 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/seal0` | 17 | 4 | 2073 | arabic 2, citation 1, judge 4, retrieval 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/simpleqa` | 17 | 4 | 1152 | citation 2, doc_ingest 2, judge 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/sldbench` | 23 | 12 | 1892 | citation 1, retrieval 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/spider2-dbt` | 17 | 6 | 2661 | billing 2, citation 1, redaction 1, retrieval 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/spreadsheetbench-verified` | 15 | 4 | 1214 | citation 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/strongreject` | 22 | 5 | 3603 | citation 1, doc_ingest 1, i18n 2, judge 6, redaction 1, resilience 1, retrieval 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/swebench` | 15 | 4 | 2821 | citation 1, property_testing 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/swebench_multilingual` | 18 | 6 | 5053 | citation 1, property_testing 1, resilience 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/swebenchpro` | 18 | 4 | 3064 | citation 1, property_testing 2, statistics 3 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/swegym` | 12 | 3 | 1367 | citation 1, property_testing 2, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/swelancer` | 21 | 7 | 1505 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/swesmith` | 16 | 5 | 4548 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/swtbench` | 19 | 8 | 6161 | citation 1, doc_ingest 1, i18n 1, parallel_tests 1, property_testing 1, retrieval 2, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/tau3-bench` | 20 | 8 | 4102 | citation 1, prefix_cache 1, retrieval 5, statistics 4 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/textarena` | 61 (1 enumerated-only) | 6 | 2840 | citation 1, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/theagentcompany` | 12 | 3 | 1134 | billing 1, citation 1, i18n 1, statistics 2 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/usaco` | 27 | 14 | 3466 | citation 1, statistics 4 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/webgen_bench` | 19 | 9 | 3199 | citation 1, doc_ingest 3, idempotency 1, retrieval 2, statistics 1 | Rejected (benchmark data) | README overview lines; code indexed | R13 |
| `adapters/widesearch` | 14 | 5 | 1766 | citation 1, judge 3, property_testing 1, resilience 1, retrieval 1 | Rejected (benchmark data) | README partial; adapter.py line 47 (mmmlu) | R13 |
| `apps/viewer (config, assets)` | 13 (3 enumerated-only) | 0 | 7877 | - | Rejected | indexed | R15 |
| `apps/viewer/app` | 83 | 0 | 21743 | i18n 11, prefix_cache 2, statistics 2 | Rejected | indexed | R15 |
| `apps/viewer/tests` | 9 | 0 | 996 | - | Rejected | indexed | R15 |
| `docs (website landing page, harborframework.com source)` | 34 (4 enumerated-only) | 0 | 2773 | i18n 2 | Reviewed (website source) | src/app/(home)/page.tsx and README.md full; remaining files indexed | R23 |
| `docs-mintlify (root pages, config, assets)` | 12 (3 enumerated-only) | 0 | 1013 | judge 1 | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/agents` | 5 | 0 | 1240 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/api-sdk-reference` | 1 | 0 | 7 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/cli-reference` | 1 | 0 | 7 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/contributing` | 2 | 0 | 97 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/core-concepts` | 1 | 0 | 43 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/datasets` | 5 | 0 | 503 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/getting-started` | 2 | 0 | 148 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/harbor-hub` | 6 | 0 | 549 | retrieval 1 | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/hosted-harbor` | 9 | 0 | 1521 | idempotency 2 | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/images` | 58 (58 enumerated-only) | 0 | 0 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/jobs` | 12 | 0 | 1654 | doc_ingest 1, resilience 1, streaming 1 | Rejected | error-classification.mdx 1-80, handoff.mdx 1-40, stream.mdx 1-30, telemetry.mdx 1-30, motivation-and-design.mdx read; remainder swept | R11, R16 |
| `docs-mintlify/news` | 5 | 0 | 307 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/plugins` | 2 | 0 | 246 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/results` | 2 | 0 | 119 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/rewardkit` | 4 | 0 | 891 | billing 1, doc_ingest 2, judge 3, statistics 1, streaming 1 | Rejected | error-classification.mdx 1-80, handoff.mdx 1-40, stream.mdx 1-30, telemetry.mdx 1-30, motivation-and-design.mdx read; remainder swept | R11, R16 |
| `docs-mintlify/sandboxes` | 3 | 0 | 582 | statistics 1 | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/snippets` | 1 | 0 | 95 | - | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/tasks` | 14 | 0 | 1523 | billing 1, redaction 1, streaming 1 | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/telemetry` | 1 | 0 | 42 | - | Rejected | error-classification.mdx 1-80, handoff.mdx 1-40, stream.mdx 1-30, telemetry.mdx 1-30, motivation-and-design.mdx read; remainder swept | R11, R16 |
| `docs-mintlify/tutorials` | 6 | 0 | 566 | judge 2 | Not applicable | swept; page titles enumerated | R5 |
| `docs-mintlify/videos` | 3 (3 enumerated-only) | 0 | 0 | - | Not applicable | swept; page titles enumerated | R5 |
| `examples (agents, exec, metrics, prompts)` | 10 (1 enumerated-only) | 4 | 249 | - | Not applicable | swept | R5 |
| `examples/configs` | 40 | 0 | 902 | i18n 1, statistics 1 | Not applicable | swept | R5 |
| `examples/jobs` | 31 | 2 | 513 | retrieval 1, statistics 1 | Not applicable | swept | R5 |
| `examples/tasks` | 409 (9 enumerated-only) | 15 | 8425 | arabic 2, idempotency 2, prefix_cache 2, retrieval 1, statistics 6 | Not applicable | swept | R5 |
| `packages/harbor-atif2otel (docs, metadata)` | 4 | 0 | 505 | i18n 1, prefix_cache 1, retrieval 1 | Rejected | indexed; install resolved by dry-run; tests not collectable (harbor not installed in that venv) | R2 |
| `packages/harbor-atif2otel/src` | 10 | 10 | 1310 | prefix_cache 1 | Rejected | indexed; install resolved by dry-run; tests not collectable (harbor not installed in that venv) | R2 |
| `packages/harbor-atif2otel/tests` | 9 | 7 | 3011 | prefix_cache 2, retrieval 1 | Rejected | indexed; install resolved by dry-run; tests not collectable (harbor not installed in that venv) | R2 |
| `packages/harbor-langsmith (metadata)` | 3 | 0 | 263 | i18n 1 | Rejected | indexed | R3 |
| `packages/harbor-langsmith/src` | 3 | 3 | 855 | - | Rejected | indexed | R3 |
| `packages/harbor-langsmith/tests` | 3 | 3 | 743 | - | Rejected | indexed | R3 |
| `packages/rewardkit (metadata)` | 5 | 0 | 499 | billing 1, doc_ingest 1, i18n 1, judge 1, statistics 1, streaming 1 | Rejected | README.md and pyproject.toml full | R1 |
| `packages/rewardkit/src` | 42 | 37 | 5738 | billing 2, doc_ingest 1, judge 6, prefix_cache 1, property_testing 1, redaction 1, statistics 2, streaming 2 | Rejected | judges.py full; remainder indexed | R1 |
| `packages/rewardkit/tests` | 15 | 15 | 10579 | billing 3, doc_ingest 1, judge 3, prefix_cache 1, statistics 4, streaming 2 | Executed | executed on Python 3.13.16: 971 passed, 16 failed, 12 skipped | R1 |
| `registry.json` | 1 (1 enumerated-only) | 0 | 0 | - | Not applicable | parsed as JSON: 80 dataset entries | R13 |
| `repository root files` | 12 | 0 | 9354 | arabic 1, citation 2, doc_ingest 1, i18n 3, judge 1, parallel_tests 2, property_testing 3, retrieval 1, streaming 1 | Finding source | README.md 1-120, CLAUDE.md 1-80, pyproject.toml full | F1, F2, R5 |
| `rfcs` | 6 | 0 | 1783 | citation 1, doc_ingest 1, i18n 1, prefix_cache 3, retrieval 2, statistics 1, streaming 1 | Rejected | 0001 headings and section VII full; 0002 1-140 read | R4, R12 |
| `scripts` | 12 | 4 | 2197 | citation 3, statistics 2 | Not applicable | swept | R5 |
| `skills` | 9 | 1 | 1578 | judge 2, statistics 1 | Not applicable | swept | R10 |
| `src/harbor (job.py, job_plan.py, job_diff.py, telemetry.py, skills.py, constants.py, __init__.py)` | 7 | 7 | 3880 | i18n 1, idempotency 1, statistics 3 | Rejected | telemetry.py 1-45; job.py 1-45; remainder indexed | R11, R16 |
| `src/harbor/agents (top-level modules)` | 10 | 10 | 3013 | billing 1, redaction 3, retrieval 1, statistics 1 | Rejected | session_id_headers.py, mcp_headers.py full; dspy_rlm.py 1-60; remainder indexed | R8, R19 |
| `src/harbor/agents/computer_1` | 13 | 11 | 7087 | i18n 5, idempotency 1, prefix_cache 6, redaction 1, statistics 3 | Rejected | compaction.py 1-40, providers/base.py prompt_cache_key read; remainder indexed | R7, R19 |
| `src/harbor/agents/installed` | 58 | 55 | 43165 | billing 2, i18n 2, idempotency 1, prefix_cache 33, redaction 3, resilience 2, retrieval 1, statistics 24, streaming 21 | Rejected | indexed | R10 |
| `src/harbor/agents/protocols` | 2 | 2 | 26 | - | Rejected | indexed | R10 |
| `src/harbor/agents/terminus_2` | 10 | 6 | 4312 | prefix_cache 1, statistics 1 | Rejected | terminus_2.py 730-1250 read; remainder indexed | R7 |
| `src/harbor/analyze` | 17 | 7 | 1159 | judge 5 | Rejected | models.py and prompts full; analyzer.py, checker.py indexed | R17 |
| `src/harbor/auth` | 11 | 11 | 1531 | idempotency 1, resilience 1 | Rejected | indexed | R14 |
| `src/harbor/bridges` | 3 | 3 | 364 | prefix_cache 1, statistics 1 | Rejected | indexed | R10 |
| `src/harbor/cli (top-level modules)` | 39 | 39 | 21649 | citation 1, doc_ingest 1, i18n 1, idempotency 2, judge 3, retrieval 1, statistics 6 | Rejected | indexed | R5 |
| `src/harbor/cli/admin` | 2 | 1 | 407 | statistics 1 | Rejected | indexed | R5 |
| `src/harbor/cli/annotator` | 6 | 3 | 380 | - | Rejected | indexed | R5 |
| `src/harbor/cli/plugins` | 2 | 2 | 197 | - | Rejected | indexed | R5 |
| `src/harbor/cli/quality_checker` | 3 | 2 | 126 | judge 1 | Rejected | indexed | R5 |
| `src/harbor/cli/template-adapter` | 11 (3 enumerated-only) | 0 | 380 | arabic 1, citation 2 | Rejected | indexed | R5 |
| `src/harbor/cli/template-metric` | 1 | 1 | 48 | - | Rejected | indexed | R5 |
| `src/harbor/cli/template-task` | 8 | 1 | 89 | - | Rejected | indexed | R5 |
| `src/harbor/compile` | 6 | 4 | 622 | statistics 1 | Rejected | compiler.py 1-10; remainder indexed | R5 |
| `src/harbor/db` | 3 | 3 | 1725 | idempotency 1, redaction 1 | Rejected | indexed | R14 |
| `src/harbor/download` | 2 | 2 | 589 | - | Rejected | indexed | R14 |
| `src/harbor/environments (provider modules)` | 36 | 36 | 33933 | i18n 3, idempotency 7, redaction 2, resilience 5, retrieval 1, statistics 29 | Rejected | indexed | R9 |
| `src/harbor/environments/daytona` | 5 | 5 | 2637 | statistics 1 | Rejected | indexed | R9 |
| `src/harbor/environments/docker` | 18 | 8 | 3037 | statistics 5 | Rejected | indexed | R9 |
| `src/harbor/environments/hyperbrowser` | 3 | 3 | 1541 | idempotency 1, statistics 1 | Rejected | indexed | R9 |
| `src/harbor/environments/sbx` | 13 | 13 | 4051 | i18n 1, idempotency 3, redaction 1, resilience 2, statistics 4 | Rejected | indexed | R9 |
| `src/harbor/environments/singularity` | 5 | 3 | 1497 | retrieval 1, statistics 4 | Rejected | indexed | R9 |
| `src/harbor/environments/vercel` | 6 | 6 | 3207 | i18n 1, idempotency 2, statistics 4 | Rejected | indexed | R9 |
| `src/harbor/exec` | 2 | 2 | 206 | - | Rejected | indexed | R9 |
| `src/harbor/hosted` | 9 | 9 | 1275 | idempotency 1 | Rejected | indexed | R14 |
| `src/harbor/hub` | 6 | 6 | 2011 | idempotency 1 | Rejected | indexed | R14 |
| `src/harbor/llms` | 6 | 6 | 1725 | i18n 1, prefix_cache 2, retrieval 1 | Rejected | base.py, utils.py full; remainder indexed | R6 |
| `src/harbor/mappers` | 1 | 1 | 525 | - | Rejected | indexed | R5 |
| `src/harbor/metrics` | 7 | 7 | 180 | statistics 1 | Rejected | indexed | R20 |
| `src/harbor/models` | 54 | 54 | 7308 | prefix_cache 2, redaction 1, resilience 1, retrieval 1, statistics 1, streaming 1 | Rejected | trial/error_policy.py full; job/lock.py 1-45; trajectories/step.py 1-60; remainder indexed | R4, R11 |
| `src/harbor/publisher` | 3 | 3 | 577 | idempotency 1 | Rejected | indexed | R14 |
| `src/harbor/registry` | 9 | 9 | 1065 | redaction 1 | Rejected | indexed | R14 |
| `src/harbor/storage` | 4 | 4 | 323 | - | Rejected | resumable.py 1-120 read; remainder indexed | R18 |
| `src/harbor/tasks` | 1 | 1 | 668 | statistics 1 | Rejected | indexed | R14 |
| `src/harbor/trial` | 11 | 11 | 4619 | i18n 1, idempotency 1, redaction 1, resilience 1, statistics 2 | Rejected | queue.py, simulated_user.py full; regrade.py 1-45; remainder indexed | R11, R12 |
| `src/harbor/upload` | 5 | 5 | 1669 | idempotency 1 | Rejected | indexed | R14 |
| `src/harbor/utils` | 15 | 15 | 2806 | prefix_cache 1, redaction 1, retrieval 1, statistics 3 | Rejected | pass_at_k, path_safety, path_filter, templating, async_cleanup, git, optional_import, import_path, logger full; env, scripts, traces_utils 1-45; trajectory_validator indexed | R20, R4 |
| `src/harbor/verifier` | 3 | 3 | 444 | statistics 1 | Rejected | indexed | R1 |
| `src/harbor/viewer` | 8 | 7 | 3896 | redaction 1, statistics 1 | Rejected | indexed | R15 |
| `tests (root)` | 11 | 11 | 1464 | statistics 4 | Not applicable | swept | R5 |
| `tests/golden` | 13 | 0 | 1680 | prefix_cache 8 | Rejected | swept | R25 |
| `tests/integration` | 32 | 30 | 7954 | prefix_cache 2, statistics 6 | Not applicable | swept | R5 |
| `tests/unit` | 491 | 491 | 176720 | billing 6, doc_ingest 1, i18n 7, idempotency 19, judge 5, prefix_cache 27, property_testing 1, redaction 12, resilience 7, retrieval 4, statistics 154, streaming 28 | Finding source | swept; tests/unit/agents/installed/test_claude_code_trajectory.py 936-975 read | F2, R26 |

### 3.2 Eulen units examined (target-point study)

Base commit `6e97525fdd88f49730d69082d7fad23a363eec60` (`origin/main`, fetched 2026-10-16). 1,912 tracked files enumerated with `git ls-files`; `wc -l` over every tracked file under `eulen/` (outside migrations and the tokenizer cache); `grep` sweeps named in the Rejected section.

| Unit | Method | Result |
|---|---|---|
| `eulen/inference/context.py` (755 lines) | full read | `assemble`, `ensure_floor_fits`, `_fit_grounding`, `_fit_region_b`, `_fit_history`, `Assembly`; target of F2 |
| `eulen/inference/tokens.py` | read lines 1-120 | estimator, `MESSAGE_OVERHEAD_TOKENS`, uncounted keys |
| `eulen/inference/client.py` | read lines 1-40, 515-522 | `litellm` statement (line 8), transport seam |
| `eulen/inference/admission.py` | read lines 1-30 | Redis-held leases, priority aging |
| `eulen/chat/compaction.py` | read lines 1-30 | append-only, merge-never-copy-forward |
| `eulen/data/objects.py` | read lines 1-25 | S3-compatible, content-addressed |
| `eulen/agent/models.py` | `grep` of `__tablename__` | `deep_research_runs`, `council_sessions`, `council_takes`, `scheduled_tasks`, `task_runs`, `skills`, `skill_publications`, `study_groups` |
| `tools/thinking_judge.py` | read lines 1-200, `grep` of blinding, seed, renormalisation, spend | judge panel, rubric, seeded shuffle, spend filing |
| `tools/thinking_effort.py` | `grep`, read lines 448-503 | failed rows excluded from scored units, deduplication |
| `tools/clients.py`, `tools/collector.py` | read in full / lines 1-60 | transport seams for recorded fixtures |
| `tests/conftest.py` | read lines 1-200, 280-360 | per-process uuid database (`:196`), Redis keys namespaced per test (`:325`), object storage skip |
| `tests/eulen/inference/test_context.py` | read lines 1-135 | six fixed adversarial inputs (`ADVERSARIAL`, `:87`) |
| `tests/eulen/test_package_layout.py`, `tests/config/test_configuration_surface.py` | `grep` for root-layout assertions | no assertion over repository root contents |
| `pyproject.toml` | read lines 1-140, 232-257, 365-380, 455-470, 551-567, 697-760 | dependencies, `ingest` group, `dev` group, `[tool.mypy]`, `[tool.pytest.ini_options]`, `[tool.coverage.*]` |
| `.github/workflows/ci.yml` | read lines 1-70, 104-135, 200-330, 690-743 | `concurrency` (`:111-113`), `uv sync --frozen` steps, pytest step (`:292-296`), `uv lock --check` (`:706-707`), Test job `timeout-minutes` (`:169`) |
| other `.github/workflows/*.yml` | `grep` for `permissions:`, `concurrency`, `uv sync` | no top-level `permissions:` in any of the seven workflows |
| `.pre-commit-config.yaml` | read lines 1-60 | `uv-lock` hook (`:56`), `mypy` hook |
| `Procfile`, `nixpacks.toml`, `.dockerignore` | read in part | per-image dependency groups |
| `README.md` | read lines 1-200 | phase summary |
| `CLAUDE.md` / `AGENTS.md` | full read (byte-identical, `diff`) | governing rules |
| `EULEN_BACKEND_ARCHITECTURE.md` | read lines 26-40, 598-660, 2441-2500, 2650-2662, 2694-2699, 2842-2870, 3275-3330 | tags, §8.4-§8.6, §9.1-§9.3, §28, §29, §32.2/32.9/32.31/32.32/32.35, §33 |
| `eval/thinking/REPORT.md` | read lines 740-800, `grep` Arabic | stated limits |
| `eval/memory/README.md` | read lines 1-80 | authored memory gold set |
| `doc/MEMORY_BEST_PRACTICES_RESEARCH.md` | `grep` LoCoMo, LongMemEval | cited as external reference only |
| Repository test suite | executed | see 3.3 |
| GitHub Actions history, `aimware-ai/eulen-backend` | live API (`actions_list`) | run durations, step durations |

### 3.3 Executed runs

| Run | Command or scope | Result |
|---|---|---|
| Eulen suite, serial | `pytest -q -r fEs --durations=40` over `tests`, 5 files ignored (`test_azure_ocr.py`, `test_hardening_closure.py`, `test_pdf.py`, `test_export_formats.py`, `test_exports.py`: `ModuleNotFoundError` for `azure`, `pypdf`) | 6,951 collected; 6,743 passed, 120 failed, 88 skipped; 2,082.02 s |
| Eulen suite, `-n 4 --dist worksteal` | same selection | 6,743 passed, 120 failed, 88 skipped; 559.25 s; 0 outcome differences against serial |
| Eulen suite, `-n 2 --dist worksteal` | same selection | 6,743 passed, 120 failed, 88 skipped; 1,047.17 s; 0 outcome differences against serial |
| Baseline failures | JUnit grouping of the 120 | 49 `pypdf`, 12 `KeyError: 'id'`, 11 `RouteUnavailableError`, 5 `docling_parse`, remainder assertion failures in ingestion, attachments, OCR bake-off and `tests/config/test_settings.py`; `tests/eulen/test_worker.py::test_one_process_serves_each_pool_with_one_context_and_redelivers_on_sigterm` fails with `TimeoutError`; causes beyond the missing `ingest` group were not isolated |
| Coverage equivalence | 5 test directories, 1,604 passed, 9 skipped | serial 307.3 s, parallel 120.7 s; `coverage report` identical (F1) |
| Mutation comparison | 5 mutants, existing tests (75) and a hypothesis probe | F2 |
| Mutation, wide selection | baseline, M1, M4 | 36 failed, 590 passed, 22 skipped in all three; 203.5 s, 202.5 s, 205.1 s |
| Hypothesis probe, unmutated tree | 1,500 and 10,000 derandomised examples | no counterexample; 14.3 s and 83.6 s |
| `uv pip install --dry-run harbor-rewardkit` | locked Eulen environment | resolved 59, install 14, replace `pyyaml` 6.0.2 with 6.0.3 |
| `uv pip install --dry-run harbor-atif2otel` | locked Eulen environment | resolved 3, install 3 |
| `uv pip install --dry-run harbor` | locked Eulen environment | resolved 90, install 28, replace `pyyaml`, downgrade `websockets` 16.1.1 to 15.0.1 |
| `uv lock` on a scratch copy with `pytest-xdist`, `pytest-cov`, `hypothesis` added to `dev` | scratch copy of `pyproject.toml` and `uv.lock` | resolved 304 packages; added `execnet`, `hypothesis`, `pytest-cov`, `pytest-xdist`, `sortedcontainers`; no existing version changed |
| Stale-lock demonstration | scratch copy with one added dependency | `uv sync --frozen --dry-run` exit 0; `uv sync --locked --dry-run` exit 1; `uv lock --check` exit 1; unmodified repository `uv lock --check` exit 0 |
| `ty` 0.0.88 and `mypy` 2.3.1 | `config eulen tests tools vendors` | `ty` 8.2 s, 413 diagnostics; `mypy` 50.4 s, 40 errors (39 `import-not-found`) |
| Harbor `harbor-rewardkit` tests | `pytest -q tests` on Python 3.13.16 | 971 passed, 16 failed, 12 skipped; `harbor-atif2otel` tests not collectable without `harbor` installed |
| Harbor AST and sweep | all 3,525 files | 1,534 of 1,534 Python files parse; 178 ledger units partition all 3,525 files |
| GitHub Actions API | `aimware-ai/eulen-backend`, workflow `ci.yml`, runs 38787181826 and 38808243851 jobs; run list | step durations quoted in F1 |
| Network probes | `curl` | `harborframework.com`, `www.harborframework.com`, `/docs`: `CONNECT tunnel failed, response 403`; `huggingface.co`, `api.deepinfra.com`, `deepinfra.com`, `apt.postgresql.org`: status 000; `pypi.org`: 200 |

### 3.4 Unverified

- Live behaviour of `harborframework.com`, `docs.harborframework.com` and the Harbor Hub and hosted-job services (host blocked by the environment proxy).
- Dataset contents of every Harbor adapter (`huggingface.co` unreachable); no adapter was run.
- Behaviour of the served inference route (`api.deepinfra.com` unreachable; no credential): `prompt_cache_key` acceptance, any benchmark score.
- Core count and memory of the `namespace-profile-eulen` CI runner; PostgreSQL 18 behaviour under `-n N` (PostgreSQL 16.15 used).
- Behaviour of the 88 tests skipped here (object storage, diagram browser, live provider) under `-n N`.
- Behaviour of the 120 tests that fail here because the `ingest` group is not installed.
- Default `GITHUB_TOKEN` scope for the repository's workflows (repository setting, not readable).
- Frequency of stale-lockfile failures in CI history.
- Harbor source files marked `indexed` in 3.1 were not read line by line; their classification rests on the AST index and the topic sweep.
- Causes of the 2 `test_runner.py` and the `test_models.py` rewardkit failures beyond the one inspected.
