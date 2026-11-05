# PrimeIntellect-ai/prime-agent and PrimeIntellect-ai/AI-Scientist evaluation

| Item | Value |
|---|---|
| Sources | `https://github.com/PrimeIntellect-ai/prime-agent`; `https://github.com/PrimeIntellect-ai/AI-Scientist` |
| prime-agent revision | `a01c7923cfcb8d130b50d24332db1413b0e7479c` (main; committed 2026-10-15 14:59:10 -0700); 1,623 tracked files (1,274 `.rs`, 117 `.py`, 121 `.md`); licence MIT (`LICENSE`) |
| AI-Scientist revision | `9d1304c0bc58d3c730a1f52c4fd22f21b98b9dce` (main of the PrimeIntellect-ai fork; committed 2024-08-22); 2,235 tracked files; licence Apache-2.0 (`LICENSE`). The fork's HEAD is an ancestor of `SakanaAI/AI-Scientist` main `1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb`, 61 commits behind; the upstream licence changed in commits `2906fcb` and `545c53b` after the fork point |
| Eulen revision | `6e97525fdd88f49730d69082d7fad23a363eec60` (`origin/main` at fetch time, 2026-10-16) |
| Declared runtime | Python 3.13 (`.python-version`, `requires-python = ">=3.13,<3.14"`); `uv sync --frozen` (uv 0.11.32); Python 3.13.16; `openai` 2.54.0, `httpx` 0.28.1 (`uv.lock`) |
| Execution environment | Linux, 4 cores, 15 GB; PyPI JSON service reachable; `api.osv.dev` refused (403) and `api.deepinfra.com` unreachable (curl status 000) from this environment; no provider credential present |
| Date | 2026-10-16 |
| Method codes | `E` enumerated (`git ls-files`); `I` indexed (module doc comment, function/class counts, line counts, 16 topic regular expressions per file by `index_rs.py`-style AST/regex pass); `S` swept (10 domain regular expressions over every text file: arabic/rtl, citation/bibliography, retrieval, ocr/pdf, billing/quota, privacy/security, web-fetch, memory/personalisation, eval/judge, education); `R` read (lines named); `D` data inspected by header, schema and spot rows; `X` executed (command run, output recorded) |

Result: 3 findings, 38 rejected items.

## 1. Findings

No finding conflicts with a `[DECIDED]` item or closes an `[OPEN]` item. Licence check per `EULEN_BACKEND_ARCHITECTURE.md` §28 (line 2441, "every dependency added after this document is written carries a licence check"): `pip-audit` 2.10.1 Apache-2.0 (PyPA; installed `METADATA` classifier), `pip-licenses` 5.5.5 MIT (`License` field), `vulture` 2.16 MIT (`License` field and `LICENSE` text). None is AGPL, SSPL or proprietary; none is imported by a process role.

### F1. Dependency advisory scan in CI

| Field | Content |
|---|---|
| What is useful | A CI job that fails on a known advisory or a yanked release in the locked dependency graph, with every exception carrying a reason and a review date |
| Where in the source | `deny.toml:7-24` (`[advisories]`, `yanked = "deny"`, `ignore` entries each with `reason` and a review date); `.github/actions/dependency-audit/action.yml:24` (`cargo-deny ... check advisories licenses`); `.github/workflows/ci.yml:455-456,482-493` (job `deny`) and `.github/workflows/continuous.yml:68-83`; `Makefile:14-15` (`make deny`); `AGENTS.md:65` ("`make deny` must stay clean"); URL `https://github.com/PrimeIntellect-ai/prime-agent` at commit `a01c7923cfcb8d130b50d24332db1413b0e7479c` |
| Why | Eulen's CI has three gate jobs, `lint` (`ci.yml:121`), `type-check` (`ci.yml:144`) and `test` (`ci.yml:162`), plus dispatch-only jobs; `grep -n -i "audit\|advis\|osv\|vuln\|safety\|dependabot\|renovate"` over `.github/workflows/*.yml`, `.pre-commit-config.yaml` and `pyproject.toml` returns only licence comments in `pyproject.toml`; `.github/` holds `actions/` and `workflows/` only. |
| How | `pip-audit` (PyPA) reads the pinned set exported from `uv.lock` with `uv export --frozen --no-hashes --no-emit-project` (`--no-dev` for the deployed set, `--all-groups` for every group) and is run with `--no-deps --disable-pip -s pypi`. |
| Proof | Executed on `uv.lock` of the Eulen revision above. Deployed set (`--no-dev`): 117 pinned packages audited, 5 packages with advisories, 22 advisory entries (21 distinct identifiers), 5.9 s wall time. All groups (`--all-groups`): 298 pins, 291 distinct packages audited, 14 packages with advisories, 61 entries (53 distinct identifiers), 8.6 s wall time. 0 packages skipped in either run. In the deployed-set run each entry names a fixed version except 1 (`PYSEC-2026-4146`, empty `fix_versions`). Reproduction: the two `uv export` forms above piped to the `pip-audit` form above. |
| Target point | `.github/workflows/ci.yml` between the `type-check` job (ends line 160) and the `test` job (line 162); optionally `pyproject.toml:367` (`dev` group) if the tool is pinned as a dependency rather than run through `uv tool run`; `uv.lock` unchanged in the second case. |
| Adoption type | Package (`pip-audit`, Apache-2.0) plus a new CI job. The cargo-deny configuration is not ported. |

### F2. Licence allow-list gate over the locked graph

| Field | Content |
|---|---|
| What is useful | Deny-by-default licence policy evaluated by tool over the resolved graph, with an explicit allow-list and a source policy |
| Where in the source | `deny.toml:26-47` (`[licenses]`, `allow = [...]`, comment "deny-by-default; the allowlist below is the exact set carried by the dependency graph"); `deny.toml:59-62` (`[sources]`, `unknown-registry = "deny"`); same CI wiring as F1 (`ci.yml:482-493`); URL and commit as F1 |
| Why | Eulen's licence check is a manual step recorded in prose: `EULEN_BACKEND_ARCHITECTURE.md:2459` ("Every dependency added ... carries a licence check as part of its adoption") and per-dependency comments in `pyproject.toml` ("Licence: ... (§28's standing check)"). The register at §28 (lines 2441-2459) lists 8 entries. No CI step evaluates licences. |
| How | `pip-licenses` (MIT) over the CI environment that `uv sync --frozen --all-groups` already builds (`ci.yml:133`), with an allow-list file and a fail-on set that includes the §28 exclusions (AGPL, SSPL, proprietary). |
| Proof | Executed. (a) Deployed set installed from `uv export --no-dev` into a clean Python 3.13 environment: `pip-licenses --from=mixed` reports 117 packages under 27 distinct licence strings (spellings such as "MIT", "MIT License", "BSD License", "BSD-3-Clause", "Apache Software License" for the same families), 3 packages carry GPL-family terms in metadata (all as one option of a multi-licence expression). (b) All 298 locked pins queried through `https://pypi.org/pypi/<name>/<version>/json` (0 errors): 17 carry GPL, LGPL or proprietary markers, 8 carry no licence metadata, 0 carry AGPL or SSPL. Only 1 of the 17 (`pi-heif`) has a §28 row. Reproduction: the commands named above. |
| Target point | `.github/workflows/ci.yml` beside the F1 job; a new allow-list file at the repository root or under `.github/`; `EULEN_BACKEND_ARCHITECTURE.md:2459` (the process sentence the gate automates); `pyproject.toml:367` (`dev` group) if pinned. |
| Adoption type | Package (`pip-licenses`, MIT) plus a new CI job and a policy file. |

### F3. Unused-callable detection

| Field | Content |
|---|---|
| What is useful | A review rule that flags exported symbols and methods with no non-test consumer |
| Where in the source | `.cursor/BUGBOT.md:10` ("Flag exported symbols, fields, and methods with zero non-test consumers ..."); `.cursor/BUGBOT.md:5-8` (no legacy scaffolding); `AGENTS.md` "Lint discipline" and "Change hygiene"; URL and commit as F1 |
| Why | `CLAUDE.md` §8.9 binds removal of unused functions, classes and modules. Eulen's lint set selects pyflakes `F` (`pyproject.toml:490-`, `select` line 510), which covers unused imports and local variables and has no rule for an unused function or method. |
| How | `vulture` (MIT) over `eulen/` at 60% minimum confidence, migrations excluded, FastAPI route decorators and pydantic hooks in `--ignore-decorators`; reporting restricted to function, method and class findings. |
| Proof | Executed (`vulture` 2.16). Raw run: 415 findings (253 variable, 101 function, 31 attribute, 22 method, 7 property, 1 class). With route and framework decorators ignored: 310 findings, of which 26 are function, method or class findings. A textual reference sweep over `eulen/`, `tools/`, `config/`, `economics/`, `vendors/` and `tests/` classifies the 26: 2 have no reference anywhere outside their definition (1 is a pydantic `model_post_init` hook, a framework call; 1 is `eulen/chat/service.py:779 generation_for`); 6 are referenced only from `tests/` (`eulen/accounts/pricing/catalog.py:280`, `eulen/chat/service.py:855,994`, `eulen/knowledge/evaluation/gold.py:210`, `eulen/knowledge/external/query.py:404`, `eulen/knowledge/sources.py:515`); `eulen/chat/compaction.py:113 sources_for` is referenced only from `tests/` and `tools/`; the remaining 17 are referenced by name from other production files (methods called through attributes; not individually verified as live). A random sample of 20 of the 284 variable and attribute findings (seed 7) shows 20 framework-declared items (ORM columns, pydantic fields, `model_config`, dataclass fields, enum members). |
| Target point | `.github/workflows/ci.yml` beside the F1 job (or `.pre-commit-config.yaml`); `pyproject.toml:367` (`dev` group); a `vulture` section or whitelist in `pyproject.toml` for the decorator ignore list. |
| Adoption type | Package (`vulture`, MIT) plus a CI step and configuration. |

## 2. Rejected

Format per item: source location, proof of rejection, conflict with a decision where one exists. "Eulen decision" cites `EULEN_BACKEND_ARCHITECTURE.md` section numbers. No rejection below reopens a `[DECIDED]` item or closes an `[OPEN]` one.

### prime-agent

#### R1. Recursive Language Model runtime and persistent Python REPL
- Source: `prime-agent-runtime/src/rlm/repl.py`, `repl.md:1-60`, `__init__.py` (`spawn`, `collect`, `list_subagents`), `README.md` (Prime Agent description).
- Proof: the runtime executes model-written Python in a persistent namespace. `grep -rniE "subprocess|os\.system|exec\(|eval\(|code.interpreter|run_code|sandbox" eulen --include=*.py` outside migrations returns 1 match, a comment (`eulen/inference/client.py:519`). Value could not be demonstrated: `api.deepinfra.com` is unreachable (status 000) and no provider credential exists in this environment. The source's own warning states the worker and kernel processes "are not a security sandbox" (`README.md`, Getting Started).
- Conflict: none stated; adoption would be a code-execution subsystem (not an enhancement).

#### R2. Subagents and inter-agent messaging (`rlm.spawn`, `agent_message`, `agent_observe`)
- Source: `skills/agent-message/SKILL.md`, `skills/agent-observe/SKILL.md`, `prime-agent-runtime/src/rlm/__init__.py:179-500`, `crates/pa-daemon/src/rlm_children/`, `agent_messaging/`.
- Proof: Eulen's multi-agent shapes are fixed: Council 4 takes + cross-review + synthesis (§13, line 1309; decision log row 42, DECIDED blueprint §7.6) and parallel multi-part research (§14.1 shape 3, line 1352). Messages between running agents have no counterpart in either.
- Conflict: §13 and §14.1 `[DECIDED]`.

#### R3. Continual harness and `/refine` (self-edited prompts, memories, skills, subagent specs)
- Source: `crates/pa-core/src/refinement/{mod,planner,executor,ranking}.rs` (3,449 lines; `planner.rs:10` system prompt), `skills/refine/SKILL.md`, `prime-agent-runtime/src/rlm/harness.py`.
- Proof: `planner.rs:10` states the refiner emits create/update/delete edits to "prompt notes, memories, skills, and subagent specs" derived from the model's own trajectory. Eulen's equivalents are fixed by decision: memory write path accepts only the student's authored turns (§11.8, line 1238; row 40 DECIDED), agent-created skills are only offered and never created silently (§15.1, line 1428; DECIDED blueprint §7.5), and region A is byte-stable and never changed per user (§8.2).
- Conflict: §11.8, §15.1, §8.2.

#### R4. Persistent thread goals (`/goal`) with token budgets and auto-continuation
- Source: `crates/pa-core/src/goals.rs:1-330`, `skills/goal/SKILL.md`, `crates/pa-types/src/goal.rs`.
- Proof: `goals.rs` defines a status machine (`idle`, `active`, `paused`, `budget_limited`, `complete`, `error`) and re-prompts the model across turns until complete. Eulen's agent-task catalogue is three shapes (§14.1, line 1352, DECIDED): recurring monitoring, deadline prep, parallel research. A fourth shape does not exist in it.
- Conflict: §14.1 `[DECIDED]`.

#### R5. Bounded autonomous mode and shell quality gates
- Source: `crates/pa-core/src/autonomous/{mod,driver,gates}.rs` (1,855 lines), `crates/pa-cli/src/headless_autonomous.rs`.
- Proof: gates are shell commands run after each turn with git-worktree snapshotting (`gates.rs` module doc). Eulen executes no shell commands (R1 grep).
- Conflict: none stated.

#### R6. Heartbeats and cron scheduling
- Source: `crates/pa-core/src/cron/` (4,058 lines), `skills/rlm-heartbeat/SKILL.md`, `crates/pa-daemon/src/scheduled_jobs/`.
- Proof: schedule grammar is `in`/`every`/`at`/five-field cron over file-backed state (`cron/mod.rs` doc). Eulen's scheduler is RFC 5545 RRULE with explicit IANA timezone, DST gap rejection, earlier-instant overlap resolution and a 5-minute floor, stored in Postgres (`eulen/agent/scheduling.py:1-207`, read in full; §14.2, lines 1364-1385; §32.8 line 2688 states "never cron").
- Conflict: §32.8.

#### R7. Compaction: token-percentage trigger with output headroom, cut points, iterative summary update
- Source: `crates/pa-core/src/session_engine/compaction.rs:16-45` (defaults), `:152-201` (`compaction_threshold`, `should_compact`), `:220-316` (usage-anchored estimate, `threshold_compaction_due`), `:455-484` (prompts, `UPDATE_SUMMARIZATION_PROMPT` folds a `<previous-summary>` into a new summary); `.changes/configurable-autocompact.md`.
- Proof: the update prompt carries the previous summary forward, which §8.6 rule 2 and §32.31 (line 2842) forbid ("merge, never copy-forward"; `eulen/chat/compaction.py:1-60` makes it structural). The trigger formula is derived from combined input+output provider limits (`compaction.rs:152-157`); Eulen's budget is a fixed 256K input ceiling set below the model's native window (§8.1, DECIDED §4.2.3). A token-trigger change cannot be measured: an AST sweep of `eulen/` finds no call to `due`, `sources_for` or `request_messages` of `eulen/chat/compaction.py` (one import of the module, `eulen/chat/runtime.py:30`, `SummaryCache` only).
- Conflict: §8.6 rule 2 and §32.31 (`[ARCHITECTURE]`).

#### R8. Provider retry policy and provider failover
- Source: `crates/pa-core/src/session_engine/provider_retry.rs:1-260`, `auto_retry.rs`, `provider_failover.rs`, `provider_park.rs`.
- Proof: capped Retry-After honouring (`max_retry_delay_ms` 60,000), 20% jitter, permanent-kind classification, 3 retries. The `openai` SDK that Eulen's client wraps (`eulen/inference/client.py:544`, `max_retries` from `inference_max_retries`, default 2, `config/base.py:397`) parses `retry-after-ms`, `retry-after` seconds and HTTP-date, caps at `MAX_RETRY_AFTER_DELAY`, and applies jitter (`openai/_base_client.py:759-826`, version 2.54.0, read). Eulen classifies 401/403/other 4xx as non-retryable rejections and 429 as a non-breaker busy state (`client.py` `translate`). Failover to a second provider contradicts the single-provider decision (§4.2.1, DECIDED).
- Conflict: failover: §4.2.1 `[DECIDED]`.

#### R9. SSE `[DONE]` marker must end the stream
- Source: `.changes/sse-done-marker-ends-stream.md`; `crates/pa-ai/src/providers/openai_completions/stream_drop.rs`.
- Proof: executed against `eulen.inference.client.InferenceClient.stream` with a local server that sends content, finish, usage, `data: [DONE]` and then keeps the body open without a terminating chunk (`stream_deadline_seconds` 8): the stream completed with events `ContentDelta, UsageReported, Finished` in 0.86 s (and in 0.62 s in the run of R10 with the same server behaviour). `openai/_streaming.py` `__stream__` breaks at `[DONE]` and closes the response (version 2.54.0, read).

#### R10. UTF-8 characters split across HTTP chunks
- Source: `.changes/http-body-utf8-across-chunks.md`.
- Proof: executed with the same server, splitting the first event inside the 4-byte emoji U+1F600 across two HTTP chunks 0.2 s apart (content `héllo 😀 مرحبا`): the client emitted the content intact (`'héllo 😀 مرحبا'`), no replacement character.

#### R11. Distinguishing a `max_tokens` stop from a finished answer
- Source: `.changes/acp-max-tokens-stop-reason.md`.
- Proof: measured incidence of a turn reaching its output bound in Eulen's recorded chat-path turns, `eval/thinking/runs/{primary,holdout,layout-ab}.jsonl`: 982 completed turns with usage; maxima of `generation_output_tokens` by wire effort: `medium` 14,176 (cap 32,000 when these runs were recorded, 64,000 since 2026-11-05), `high` 27,530 (48,000, now 96,000), `max` 35,358 (64,000, now 128,000), `low` 17,007 (config default 16,000, unchanged; that answer's last sentence is complete). Caps from `config/base.py`. 0 turns at a production cap. In `eval/launch/load_test_256k/responses.jsonl`, 7 of 240 responses carry `finish_reason` `length` under the test's own deliberately small bound.

#### R12. Distinguishing a truncated JSON reply from a malformed one
- Source: `crates/pa-core/src/refinement/planner.rs:19,55-101` (`TRUNCATED_JSON_ERROR`, `is_incomplete_json`, `extract_json_object`).
- Proof: Eulen's primary structured path maps the library's truncation exception to `StructuredOutputError` (`eulen/inference/structured.py` `IncompleteOutputException` branch, read in full). Measured incidence of calls near the bound: `eval/memory/v1/evidence/extraction-*.jsonl`, 2,064 rows, maximum `output_tokens` 4,316 against the 16,000 `low` bound (`config/base.py:341`); 172 rows used the JSON-object fallback. 0 rows near the bound.

#### R13. Agent Skills standard (frontmatter name/description rules, `disable-model-invocation`, `/skill:` expansion, Python-backed skills)
- Source: `crates/pa-core/src/skills/mod.rs:1-260` (`MAX_NAME_LENGTH` 64, `MAX_DESCRIPTION_LENGTH` 1024, `validate_name`, `format_skills_for_prompt`), `skills/skill-creator/SKILL.md`, `skills/skill-creator/references/python-skills.md`.
- Proof: Eulen skills are database rows with a closed provenance enum, a per-user deterministic catalogue (name + bounded description) and a body loaded only on invocation (`eulen/agent/skills.py:1-200`, read; §15.3, line 1446). Names are display strings (`eulen/agent/schemas.py:149`, 200 characters), not directory identifiers. Python-backed skills execute code (R1).
- Conflict: none stated.

#### R14. Telemetry must never block the critical path (hanging-sink regression test)
- Source: `AGENTS.md` "Performance and the critical path"; `crates/pa-telemetry/`.
- Proof: Eulen's analytics write on the request side is a database insert in the causing transaction (`eulen/analytics/outbox.py:170-173`, `record` takes an `AsyncSession`); `grep -rln "tinybird\|analytics"` over `eulen/chat`, `eulen/inference` and `eulen/agent` returns only `agent/{monitoring,router,tasks}.py`; delivery is a worker job (§32.63, row 69).

#### R15. Tool-argument schema validation with primitive coercion
- Source: `crates/pa-agent/src/validation.rs` (314 lines).
- Proof: Eulen registers one tool, `build_search_tool` (`eulen/agent/research_tools.py:232`; the only `def build_` in the module), with one required string argument (`:70-79`); the tool loop parses the argument object and rejects non-objects (`eulen/agent/toolloop.py` `_execute`).

#### R16. Local daemon, session persistence, workspace snapshots, update flow and distribution
- Source: `crates/pa-daemon/` (318 files), `crates/pa-core/src/{workspace_snapshot,update,platform,kernel,packages,session}/`, `crates/pa-cli/src/{update_flow,daemon_discovery,incident}/`, `install-rust.sh`, `install.ps1`, `packaging/`, `scripts/release/`, `.github/workflows/{release,release-prepare,nightly,windows-runtime-triage}.yml`.
- Proof: module docs (`I`) describe a local single-user daemon over Unix sockets with file-backed journals and process leases. Eulen's equivalents are Postgres rows and ARQ jobs (§32.1, §32.7). Sweep `S`: 0 Arabic, citation, retrieval or billing-relevant content in these units.

#### R17. Terminal UI, keybindings, themes, markdown rendering, tmux/OSC52 clipboard
- Source: `crates/pa-tui/` (298 files, 143,406 lines), `vendor/crossterm/` (50 files), `crates/pa-types/src/themes.rs`.
- Proof: Eulen exposes an HTTP/SSE API only (§1, line 73). `S`: the `arabic_rtl` regex matches 2 files in the repository, `crates/pa-core/assets/export-html/vendor/highlight.min.js` (a vendored syntax-highlighter table) and `crates/pa-core/src/tools/path_utils.rs` (lines 162, 314, 349: "right-to-left" path resolution); neither handles Arabic text.

#### R18. Provider wire formats other than the OpenAI-compatible route; subscription OAuth flows; model catalogue
- Source: `crates/pa-ai/src/providers/{anthropic,bedrock,google*,mistral,openai_codex_responses,openai_responses*,azure_openai_responses}`, `crates/pa-ai/src/oauth/`, `crates/pa-ai/src/models_generated.rs` (4,574 lines), `crates/pa-ai/src/cache_pricing.rs`, `crates/pa-models/`.
- Proof: Eulen serves one provider and model through one OpenAI-compatible endpoint (§4.2.1, §32.9; DECIDED). `cache_pricing.rs` is Anthropic cache pricing; Eulen's cached-input price is `eulen/accounts/pricing/catalog.toml` (DeepInfra).
- Conflict: §4.2.1 `[DECIDED]`.

#### R19. MCP host, MCP OAuth, MCP skill
- Source: `crates/pa-core/src/mcp/` (19 files, 10,920 lines), `prime-agent-runtime/src/rlm/mcp.py`, `skills/mcp/SKILL.md`.
- Proof: `grep -rniE "\bmcp\b|model context protocol" eulen --include=*.py` returns 0 matches.

#### R20. Agent trace upload, usage-attribution rows, semantic-edge request ledger
- Source: `crates/pa-core/src/agent_traces/`, `crates/pa-daemon/src/rlm_ledger/`, `crates/pa-core/src/session_engine/semantic_edges/`, `.changes/child-usage-attribution-rows.md`, `.changes/feat-rust-semantic-edges.md`.
- Proof: trace upload sends session transcripts to a Prime service under consent (no Eulen counterpart; transcripts stay in Eulen's Postgres, §4.6). Idempotent attribution by stable report identity: Eulen's ledger rows carry `step_key` and per-run `(task_id, scheduled_instant)` uniqueness (§14.2, line 1383; `eulen/inference/client.py` `Embedding.as_model_call(step_key=...)`). Per-request id: Eulen records `provider_request_id` on every generation (`eulen/chat/turn.py:1296`).

#### R21. System-prompt layers, `prime-agent prompt` dump, per-model prompt rules
- Source: `crates/pa-core/src/prompts/layers/{core,usage,opinionated,bash-over-subprocess}.md`, `prompts/system_prompt.rs`, `crates/pa-cli/src/prompt_command.rs`.
- Proof: layer text is coding-harness instruction (`core.md` headings: Core tools, Subagents, Continual Harness, Compaction, Goal, Heartbeat, MCP, Skills). The static-prefix-then-session-values layering is Eulen's region A / B / C order (§8.2, lines 548-575) with a measured cache effect (`eval/economics/cache_layout.json`). User-visible strings are bound by `EULEN_VOICE.md`.

#### R22. Skills for web search (Serper), image attachment, file edit; Prime Intellect platform skill
- Source: `skills/websearch/`, `skills/attach-image/`, `skills/edit/`, `skills/prime-intellect/` (SKILL.md and 4 references).
- Proof: Eulen's search providers are Brave primary and Tavily secondary, chosen by a bilingual measurement (§32.11, line 2707; §33.1 item 7); Serper was not in that evaluation and no credential exists here to run one. The served model is text-only (§33.1 item 5 note; DECIDED §4.2.1), so image attachment to the model has no route. The Prime Intellect skill documents that vendor's compute, sandbox, environment and inference services; Eulen's inference host is DeepInfra (DECIDED).

#### R23. Factory machines (state-machine workflows of subagents)
- Source: `prime-agent-runtime/src/rlm/factory.py` (4,987 lines), `machines/{builder,pr-manager,review-sweep}/MACHINE.md`, `skills/factory/SKILL.md`.
- Proof: machines orchestrate coding subagents over git working trees (`MACHINE.md` files). Same grounds as R1 and R2.

#### R24. Stable-hash CI test sharding and touched-crate PR selection
- Source: `scripts/ci_test_shard.py:1-80`, `scripts/ci_pr_crates.py`, `.github/workflows/ci.yml:1-200` (shard count `SHARD_COUNT`, summary audit).
- Proof: not demonstrable here. Eulen's CI is one job running one process (`.github/workflows/ci.yml:296`); a sharded layout needs the runner fleet, which this environment does not have, and the in-process alternative's measured effect is a separate evaluation (`origin/claude/harbor-framework-evaluation`, `mooring/harbor.md`). A selection rule over Eulen's 354 tracked files under `tests/` was not measured: the share of commits touching only non-code paths since 2026-08-01 is 43 of 120, but which of them triggered `ci.yml` runs was not read from the Actions API.

#### R25. Workflow hygiene: actions pinned by commit SHA, `permissions: contents: read`, `persist-credentials: false`, draft-PR skip, per-job `timeout-minutes`, contributor vouch gate
- Source: `.github/workflows/ci.yml:53-100`, `contribution-gate.yml`, `.github/VOUCHED.td`.
- Proof: Eulen's `ci.yml` has no workflow-level `permissions` block and uses tag pins (`actions/checkout@v5`, `ci.yml:125`); the repository's default token permission is a repository setting that is not readable from this environment, so an effect could not be executed. The vouch gate serves public pull requests; Eulen's repository is organisation-private.

#### R26. Repository review automation: BUGBOT rules, codebase-health file-size report, daily stats, Slack discussion notifier
- Source: `.cursor/BUGBOT.md`, `.github/workflows/{codebase-health,daily-stats,discussion-slack}.yml`, `scripts/daily_stats.py`.
- Proof: the zero-consumer rule is the basis of F3. The 2,000-line advisory is a Rust style rule (`AGENTS.md` "Style and structure"); `CLAUDE.md` of Eulen sets no file-size rule. The remainder reports prime-agent's own adoption metrics.

#### R27. Parity-diff and differential-test methodology against the TypeScript binary
- Source: `AGENTS.md` "Merge gates" (parity-diff evidence), `scripts/review_*_parity.py` (26 scripts), `crates/pa-cli/tests/*differential*`.
- Proof: each script compares the Rust port with a TypeScript reference binary (`AGENTS.md` Repository section: "Parity ground truth ... TS implementation"). Eulen has no second implementation.

#### R28. Tool-output truncation and bounded-memory output accumulator
- Source: `crates/pa-core/src/tools/{truncate,output_accumulator}.rs`.
- Proof: limits apply to shell output (line limit 2,000 and byte limit). Eulen's tool output bounds live in the tool executors (`eulen/agent/research_tools.py:117-129`, `take_results`, `take_characters`, hidden budgets, §14.4).

### AI-Scientist

#### R29. LLM paper reviewer: NeurIPS-form prompt, few-shot, ensemble, reflection, meta-review, score averaging
- Source: `ai_scientist/perform_review.py:1-395`; benchmark `review_iclr_bench/iclr_analysis.py`, `llm_reviews/*.csv`, `ratings_subset.tsv`.
- Proof: executed over the repository's own data (500 ICLR papers, 184 accepted, base rate 0.368; every review file matches all 500 ids): `gpt-4o-2024-05-13 reflect5 ensemble5`: accuracy 0.680, balanced accuracy 0.606, F1 0.429, AUC of `Overall` vs decision 0.665; `gpt-4o fewshot1 reflect5 ensemble5`: 0.696 / 0.602 / 0.372 / 0.691; `gpt-4o` single pass: 0.656 / 0.585 / 0.403 / 0.601; `gpt-4o reflect5`: 0.676 / 0.600 / 0.413 / 0.658; `gpt-4o-mini fewshot1 reflect5 ensemble5`: 0.648 / 0.525 / 0.111 / 0.624 (accept rate 0.028); `claude-3-5-sonnet reflect5 ensemble5`: 0.398 / 0.524 / 0.550 / 0.621 (accept rate 0.970). The mean human rating gives AUC 0.955 against the same decision. Ensemble-plus-synthesis is the Council mechanism already decided (§13, row 42). A review-of-a-draft capability appears in neither `EULEN_UX_BLUEPRINT.md` nor `EULEN_BACKEND_ARCHITECTURE.md` (`grep -n -i "peer.review\|review my\|reviewer\|rubric\|self-critique\|reflection"` over the blueprint returns lines 547 and 885, neither a feature); the data is English machine-learning venue text.
- Conflict: none stated; absent from scope.

#### R30. Reflection loop with an "I am done" convergence token
- Source: `ai_scientist/perform_review.py:140-160`, `generate_ideas.py:129-165`.
- Proof: each round replays the history and appends one instruction (an append, compatible with §9.4). Eulen's quality loop on grounded answers is the verbatim-substring citation check with one corrective regeneration (§10.12). No measurement exists in the source of rounds saved or quality gained beyond the benchmark in R29, where `reflect5` moved balanced accuracy from 0.585 to 0.600.

#### R31. Idea generation and Semantic-Scholar novelty-check loop
- Source: `ai_scientist/generate_ideas.py:1-551` (`search_for_papers`, `check_idea_novelty`).
- Proof: the loop asks the model after every search whether it has decided (`"Decision made: novel"` string match); Eulen's Deep Research stop condition is computed from term statistics with no model call (§12.3 line 1261, §32.47 line 2936; `eulen/agent/stopcondition.py:1-245`, read in full). Semantic Scholar is already built as best-effort enrichment, off until named (decision log row 36). Idea generation is not a Eulen capability.
- Conflict: §32.47 (`[ARCHITECTURE]`).

#### R32. LaTeX writeup pipeline: section prompts, citation loop, `\cite`/figure/duplicate checks, `chktex`, `pdflatex`
- Source: `ai_scientist/perform_writeup.py:1-631`.
- Proof: Eulen's Writer stores structured JSON blocks whose citations are `(chunk_id, quote, page)` verified as literal substrings of the cited chunk (`eulen/workspace/writer_content.py:36-50`, §32.54), so a citation key absent from a bibliography cannot be expressed. `grep -n -i "latex\|\.tex"` over `EULEN_UX_BLUEPRINT.md` and `EULEN_BACKEND_ARCHITECTURE.md` returns only an unrelated architecture line (520). Compilation shells out to `pdflatex` and `chktex` (R1 grounds).

#### R33. `llm.py` provider wrappers, `backoff` decorator, `extract_json_between_markers`
- Source: `ai_scientist/llm.py:1-238`.
- Proof: per-model `if` branches for 4 hosted models; `backoff.on_exception(backoff.expo, (RateLimitError, APITimeoutError))` retries without a bound; JSON is taken from a fenced block by string search and returns `None` on a parse failure. Eulen's client retries through the SDK with a bounded count (R8) and validates structured output through `instructor` with `json-repair` (§32.10).

#### R34. Experiment execution, GPU worker pool, open-ended driver
- Source: `ai_scientist/perform_experiments.py:1-166`, `launch_scientist.py:1-442`, `experimental/launch_oe_scientist.py`.
- Proof: runs LLM-edited `experiment.py` via `subprocess.run` with 7,200 s timeouts; the README warns it "will execute LLM-written code". Eulen executes no model code (R1 grep).

#### R35. Experiment templates (nanoGPT, nanoGPT_lite, grokking, 2d_diffusion), dataset preparation scripts
- Source: `templates/*` (45 files), `data/*`.
- Proof: PyTorch training scripts, plotting scripts, LaTeX style files and seed ideas (`templates/nanoGPT/ideas.json`: 52 ideas with keys `Name, Title, Experiment, Interestingness, Feasibility, Novelty, novel`). No relation to a study assistant.

#### R36. Datasets: 1,019 parsed ICLR paper texts, stored LLM reviews, ratings, generated example papers
- Source: `review_iclr_bench/iclr_parsed/` (1,019 `.txt`, 71 MB, 16,649 to 221,529 bytes each), `review_iclr_bench/llm_reviews/` (6 CSV of 500 rows), `review_ai_scientist/` (ratings CSV, 10 parsed papers), `example_papers/` (10 papers: 20 pdf, 435 png, 429 json, 79 py).
- Proof: only 500 of the 1,019 paper ids appear in `ratings_subset.tsv`. All texts are English machine-learning submissions; the copyright status of each paper text is not stated in the repository (`LICENSE` is the repository's own Apache-2.0). Eulen's gold sets are bilingual with a language-parity requirement (decision log row 67; `eval/gold/`).

#### R37. Few-shot review examples (3 papers with reviews)
- Source: `ai_scientist/fewshot_examples/` (9 files; `attention.json` has the single key `review`).
- Proof: three machine-learning papers; same grounds as R36.

#### R38. Upstream relicensing
- Source: `SakanaAI/AI-Scientist` commits `2906fcb` ("Update license from Apache 2.0 to AI Scientist License 1.0") and `545c53b` ("Add License and Responsible Use information"), after the fork point `9d1304c`.
- Proof: `git merge-base --is-ancestor 9d1304c upstream/main` true; `git rev-list --count 9d1304c..upstream/main` = 61. The evaluated fork carries Apache-2.0. No code, prompt text or data from either source is copied by any finding.

## 3. Coverage ledger

Method codes are in the header table. Every tracked file of each source appears in exactly one row (prime-agent 1,623 files in 496 rows; AI-Scientist 2,235 files in 68 rows; counts printed by the generator and checked against `git ls-files`). A row whose method is `I+S` was classified from the module doc comment, function/class index and topic sweep and was not read in full; the content of those units is therefore unverified beyond that (see "Unverified").

### 3.1 prime-agent (`a01c7923cfcb8d130b50d24332db1413b0e7479c`)

| Unit | Files | Lines | Classification | Method |
|---|---:|---:|---|---|
| `.cargo/config.toml` | 1 | 6 | other | E+I |
| `.changes/` | 71 | 149 | notes: bug-fix change log (71) | R all 71 files in full; each tested against Eulen where it concerns a shared surface (X for SSE/UTF-8) |
| `.cursor/BUGBOT.md` | 1 | 61 | overlap: review rules (zero-consumer symbols rule) | R lines 1-40 of 61 |
| `.github/VOUCHED.td` | 1 | 7 | out of domain: repository automation | E+S |
| `.github/actions/dependency-audit/action.yml` | 1 | 25 | overlap: dependency audit action (cargo-deny advisories + licenses) | R in full (25 lines) |
| `.github/pull_request_template.md` | 1 | 31 | out of domain: repository automation | E+S |
| `.github/scripts/discussion-notifier/notify.py` | 1 | 479 | out of domain: repository automation | E+S |
| `.github/scripts/discussion-notifier/test_notify.py` | 1 | 620 | out of domain: repository automation | E+S |
| `.github/workflows/ci.yml` | 1 | 519 | overlap: CI gates, test sharding, dependency-audit job | R lines 1-200 of 519; X grep -n for dependency-audit (lines 455, 483-493) |
| `.github/workflows/codebase-health.yml` | 1 | 115 | out of domain: release and repository automation workflow | I+S |
| `.github/workflows/continuous.yml` | 1 | 314 | overlap: CI (dependency-audit job) | X grep -n (lines 68-83); I+S rest |
| `.github/workflows/contribution-gate.yml` | 1 | 41 | out of domain: release and repository automation workflow | I+S |
| `.github/workflows/daily-stats.yml` | 1 | 110 | out of domain: release and repository automation workflow | I+S |
| `.github/workflows/discussion-slack.yml` | 1 | 76 | out of domain: release and repository automation workflow | I+S |
| `.github/workflows/nightly.yml` | 1 | 449 | out of domain: release and repository automation workflow | I+S |
| `.github/workflows/release-prepare.yml` | 1 | 371 | out of domain: release and repository automation workflow | I+S |
| `.github/workflows/release.yml` | 1 | 1382 | out of domain: release and repository automation workflow | I+S |
| `.github/workflows/windows-runtime-triage.yml` | 1 | 293 | out of domain: release and repository automation workflow | I+S |
| `.gitignore` | 1 | 13 | other | E+I |
| `AGENTS.md` | 1 | 216 | governance: development rules | R lines 1-150 of 216 |
| `CONTRIBUTING.md` | 1 | 44 | governance | I+S |
| `Cargo.lock` | 1 | 3473 | data: lockfile | E+I |
| `Cargo.toml` | 1 | 142 | build: workspace manifest | E+I |
| `LICENSE` | 1 | 26 | licence: MIT, Prime Intellect Ltd | R head (5 lines) |
| `Makefile` | 1 | 198 | overlap: local gate targets (make deny, make check) | X grep -n deny (lines 14-15); I rest |
| `README.md` | 1 | 170 | governance: product description | R lines 1-120 of 170 |
| `crates/pa-agent/Cargo.toml` | 1 | 17 | build: crate manifest | E+I |
| `crates/pa-agent/README.md` | 1 | 16 | governance: crate scope | I |
| `crates/pa-agent/src/abort.rs` | 1 | 228 | overlap: agent loop (manifest, README, types, stream, scripted provider) | I+S |
| `crates/pa-agent/src/agent.rs` | 1 | 1548 | overlap: agent loop (manifest, README, types, stream, scripted provider) | I+S |
| `crates/pa-agent/src/agent_loop/` | 7 | 1508 | overlap: tool-call loop | I+S; compared with eulen/agent/toolloop.py (R) |
| `crates/pa-agent/src/lib.rs` | 1 | 31 | overlap: agent loop (manifest, README, types, stream, scripted provider) | I+S |
| `crates/pa-agent/src/scripted.rs` | 1 | 448 | overlap: agent loop (manifest, README, types, stream, scripted provider) | I+S |
| `crates/pa-agent/src/stream.rs` | 1 | 361 | overlap: agent loop (manifest, README, types, stream, scripted provider) | I+S |
| `crates/pa-agent/src/types.rs` | 1 | 628 | overlap: agent loop (manifest, README, types, stream, scripted provider) | I+S |
| `crates/pa-agent/src/validation.rs` | 1 | 314 | overlap: tool-argument validation | I+S; compared with eulen/agent/research_tools.py (one registered tool) |
| `crates/pa-agent/tests/` | 1 | 715 | overlap: agent loop (manifest, README, types, stream, scripted provider) | I+S |
| `crates/pa-ai/Cargo.toml` | 1 | 62 | build: crate manifest | E+I |
| `crates/pa-ai/README.md` | 1 | 16 | governance: crate scope | I |
| `crates/pa-ai/src/cache_pricing.rs` | 1 | 90 | overlap: cache pricing | I+S |
| `crates/pa-ai/src/env_api_keys.rs` | 1 | 135 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/event_stream.rs` | 1 | 403 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/lib.rs` | 1 | 66 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/models.rs` | 1 | 120 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/models_generated.rs` | 1 | 4574 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/oauth/` | 10 | 5006 | out of domain: subscription OAuth flows | I+S |
| `crates/pa-ai/src/prime_inference_differential_test.rs` | 1 | 181 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/providers/` | 45 | 22794 | out of domain: non-Eulen provider wire formats | I+S |
| `crates/pa-ai/src/registry.rs` | 1 | 183 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/stream.rs` | 1 | 425 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/types.rs` | 1 | 216 | out of domain: provider registry, catalog, event stream | I+S |
| `crates/pa-ai/src/utils_inner/` | 15 | 3622 | overlap: SSE, JSON repair, overflow, retry-after parsing | I+S; behaviours probed against Eulen client by X (done-marker, UTF-8 split) |
| `crates/pa-ai/tests/` | 5 | 450 | tests | E+S |
| `crates/pa-cli/Cargo.toml` | 1 | 115 | build: crate manifest | E+I |
| `crates/pa-cli/README.md` | 1 | 123 | governance: crate scope | I |
| `crates/pa-cli/src/args.rs` | 1 | 613 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/client_settings.rs` | 1 | 379 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/client_traces.rs` | 1 | 371 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/client_update.rs` | 1 | 83 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/codex_subscription_login.rs` | 1 | 356 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/command_registry.rs` | 1 | 638 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/config.rs` | 1 | 194 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/config_command.rs` | 1 | 136 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/daemon_client.rs` | 1 | 421 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/daemon_command.rs` | 1 | 719 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/daemon_discovery/` | 6 | 2716 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/daemon_mode.rs` | 1 | 21 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/daemon_session_list.rs` | 1 | 506 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/factory_command.rs` | 1 | 534 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/file_processor.rs` | 1 | 204 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/global_flags.rs` | 1 | 268 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/headless_autonomous.rs` | 1 | 292 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/incident/` | 5 | 1689 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/initial_message.rs` | 1 | 53 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/installer_update.rs` | 1 | 418 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/interactive_mode.rs` | 1 | 659 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/interactive_mode/` | 4 | 2032 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/lib.rs` | 1 | 370 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/list_models.rs` | 1 | 182 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/main.rs` | 1 | 20 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/mcp_command.rs` | 1 | 512 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/mcp_login.rs` | 1 | 562 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/mode.rs` | 1 | 362 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/package_command.rs` | 1 | 875 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/piped_stdin.rs` | 1 | 137 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/prime_inference_login.rs` | 1 | 1152 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_autonomous.rs` | 1 | 107 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_boundary.rs` | 1 | 212 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_boundary/` | 4 | 2468 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_goal.rs` | 1 | 1525 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_model_tests.rs` | 1 | 231 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_rlm.rs` | 1 | 1255 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_runtime.rs` | 1 | 2029 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_runtime/` | 1 | 238 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/print_session_command.rs` | 1 | 643 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/prompt_command.rs` | 1 | 248 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/provider_login.rs` | 1 | 675 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/provider_login/` | 1 | 316 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/public_command.rs` | 1 | 1104 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/self_update.rs` | 1 | 180 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/session_export.rs` | 1 | 72 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/sessions_table_format.rs` | 1 | 479 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/subscription_login.rs` | 1 | 603 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/telemetry_notice.rs` | 1 | 70 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/traces_login.rs` | 1 | 711 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/update_flow/` | 13 | 4033 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/src/util_time.rs` | 1 | 20 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-cli/tests/` | 54 | 41254 | out of domain: CLI composition, installer, update, daemon discovery | I+S (module docs, topic sweep) |
| `crates/pa-core/Cargo.toml` | 1 | 119 | build: crate manifest | E+I |
| `crates/pa-core/README.md` | 1 | 112 | governance: crate scope | R |
| `crates/pa-core/assets/export-html/NOTICE.md` | 1 | 15 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/assets/export-html/template.css` | 1 | 1021 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/assets/export-html/template.html` | 1 | 50 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/assets/export-html/template.js` | 1 | 1693 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/assets/export-html/vendor/highlight.min.js` | 1 | 1213 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/assets/export-html/vendor/marked.min.js` | 1 | 7 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/examples/kernel_bench.rs` | 1 | 239 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/examples/session_open_bench.rs` | 1 | 53 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/agent_traces.rs` | 1 | 744 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/agent_traces/` | 6 | 4047 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/auth/` | 12 | 5270 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/autonomous/` | 3 | 1855 | overlap: bounded autonomous continuation | I+S (module docs); concept read via skills/goal/SKILL.md and pa-core/README.md |
| `crates/pa-core/src/cron/` | 8 | 4058 | overlap: scheduling | I+S (module docs, topic sweep); compared with eulen/agent/scheduling.py (R) |
| `crates/pa-core/src/export_html/` | 4 | 1496 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/goals.rs` | 1 | 717 | overlap: persistent goals | R lines 1-330 of 717; compared with EULEN_BACKEND_ARCHITECTURE.md section 14.1 |
| `crates/pa-core/src/kernel/` | 31 | 11558 | out of domain: host of a local Python kernel | I+S |
| `crates/pa-core/src/lib.rs` | 1 | 79 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/mcp/` | 19 | 10920 | out of domain: MCP host and OAuth | I+S; grep eulen for mcp = 0 matches (X) |
| `crates/pa-core/src/models/` | 12 | 4197 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/packages/` | 16 | 6339 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/platform/` | 7 | 1985 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/prompts/` | 9 | 1445 | overlap: prompt layering | I+S; layers/*.md headings read |
| `crates/pa-core/src/refinement/` | 4 | 3453 | overlap: continual harness | R mod.rs 1-200, planner.rs 1-140 of 3,449 lines; I+S rest |
| `crates/pa-core/src/resources/` | 2 | 708 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/session/` | 17 | 6511 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/session_engine/` | 86 | 42365 | out of domain: local coding-session engine (non-overlap units) | I+S (module docs, topic sweep) |
| `crates/pa-core/src/settings/` | 8 | 3232 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/skills/` | 6 | 1727 | overlap: skills | R mod.rs 1-260 of 1,727 lines; I+S rest; compared with eulen/agent/skills.py |
| `crates/pa-core/src/slash_command_args.rs` | 1 | 457 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/tools/` | 16 | 5577 | out of domain: shell, edit and file tools | I+S |
| `crates/pa-core/src/update/` | 7 | 3578 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/src/workspace_snapshot/` | 5 | 3764 | out of domain: local agent runtime (settings, packages, update, platform, auth, models, session files, export, snapshots, traces) | I+S |
| `crates/pa-core/tests/` | 30 | 12264 | tests: core engine | E+S |
| `crates/pa-daemon/Cargo.toml` | 1 | 53 | build: crate manifest | E+I |
| `crates/pa-daemon/README.md` | 1 | 272 | governance: crate scope | I |
| `crates/pa-daemon/src/acp/` | 10 | 5549 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/agent_engine.rs` | 1 | 322 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/agent_engine/` | 27 | 13919 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/agent_message_broadcast.rs` | 1 | 141 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/agent_message_ingest.rs` | 1 | 302 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/agent_messaging.rs` | 1 | 197 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/agent_messaging/` | 3 | 1681 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/agent_roster.rs` | 1 | 716 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/async_safe_runtime.rs` | 1 | 68 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/auto_compaction.rs` | 1 | 228 | overlap: compaction hosting | I+S |
| `crates/pa-daemon/src/autonomous_continuation.rs` | 1 | 476 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/backpressure.rs` | 1 | 318 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/bash_notices.rs` | 1 | 150 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/boot_reap.rs` | 1 | 1035 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/branch_navigation.rs` | 1 | 760 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/child_status_notices.rs` | 1 | 135 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/compact_autorefine.rs` | 1 | 505 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/compaction.rs` | 1 | 630 | overlap: compaction hosting | I+S |
| `crates/pa-daemon/src/compaction_outcome.rs` | 1 | 76 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/compaction_supervision.rs` | 1 | 1045 | overlap: compaction hosting | I+S |
| `crates/pa-daemon/src/context_tree_cache.rs` | 1 | 600 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/context_tree_children.rs` | 1 | 653 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/create_reuse.rs` | 1 | 500 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/descriptor.rs` | 1 | 634 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/engine.rs` | 1 | 496 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/engine/` | 3 | 1329 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/factory_activity.rs` | 1 | 139 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/framing.rs` | 1 | 6 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/goal_continuation.rs` | 1 | 574 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/goal_state_persist.rs` | 1 | 302 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/herdr.rs` | 1 | 1751 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/hold_refusal.rs` | 1 | 753 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/image_route.rs` | 1 | 591 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/input_pause_lease.rs` | 1 | 441 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/journal.rs` | 1 | 1161 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/lease.rs` | 1 | 1021 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/lib.rs` | 1 | 131 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/main.rs` | 1 | 47 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/mcp_connections.rs` | 1 | 185 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/mcp_login.rs` | 1 | 455 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/messaging.rs` | 1 | 682 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/model_allowlist.rs` | 1 | 380 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/model_catalog.rs` | 1 | 912 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/model_switch.rs` | 1 | 553 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/overflow_compaction.rs` | 1 | 949 | overlap: overflow compact-and-retry | I+S |
| `crates/pa-daemon/src/ownership.rs` | 1 | 409 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/paths.rs` | 1 | 191 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/peer.rs` | 1 | 645 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/peer_client.rs` | 1 | 159 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/peer_tickets.rs` | 1 | 410 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/platform/` | 2 | 176 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/prompt_admission.rs` | 1 | 681 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/protocol.rs` | 1 | 1328 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/queue_commands.rs` | 1 | 734 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/recovery_pacing.rs` | 1 | 88 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/registration.rs` | 1 | 672 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/registry.rs` | 1 | 799 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/revival_gate.rs` | 1 | 335 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rlm_child_model.rs` | 1 | 632 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rlm_child_usage.rs` | 1 | 252 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rlm_children.rs` | 1 | 948 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rlm_children/` | 7 | 5723 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rlm_ledger.rs` | 1 | 968 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rlm_ledger/` | 3 | 1760 | overlap: child usage attribution | I+S; .changes/child-usage-attribution-rows.md read |
| `crates/pa-daemon/src/rlm_roster.rs` | 1 | 487 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rlm_surface.rs` | 1 | 218 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/roster_activity.rs` | 1 | 479 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/rpc/` | 7 | 2613 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/saved_session_commands.rs` | 1 | 1145 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/scheduled_jobs.rs` | 1 | 485 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/scheduled_jobs/` | 2 | 849 | overlap: scheduling | I+S |
| `crates/pa-daemon/src/scheduling_catalog.rs` | 1 | 1198 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_archive.rs` | 1 | 451 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_bindings.rs` | 1 | 359 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_catalog.rs` | 1 | 196 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_commands.rs` | 1 | 215 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_custom.rs` | 1 | 1047 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_export.rs` | 1 | 314 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_input_pause.rs` | 1 | 397 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_navigation.rs` | 1 | 948 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_scan.rs` | 1 | 331 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_stats.rs` | 1 | 239 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_stats/` | 1 | 555 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_store.rs` | 1 | 174 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_store/` | 9 | 4869 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_store_info_tests.rs` | 1 | 1213 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_store_stream_tests.rs` | 1 | 138 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_store_window_tests.rs` | 1 | 588 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_tree.rs` | 1 | 620 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/session_usage.rs` | 1 | 812 | overlap: usage accounting | I+S |
| `crates/pa-daemon/src/setting_switches.rs` | 1 | 1221 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/side_question.rs` | 1 | 591 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/signal_drain.rs` | 1 | 78 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/snapshot_stream.rs` | 1 | 620 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/socket.rs` | 1 | 611 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/state_getters.rs` | 1 | 294 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/state_getters/` | 2 | 1288 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/stop_cleanup.rs` | 1 | 849 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/streaming.rs` | 1 | 315 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor.rs` | 1 | 538 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor/` | 17 | 12591 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor_link.rs` | 1 | 295 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor_lost.rs` | 1 | 144 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor_parent_death.rs` | 1 | 235 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor_roster.rs` | 1 | 580 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor_roster/` | 2 | 1445 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/supervisor_roster_seed.rs` | 1 | 1098 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/test_support.rs` | 1 | 10 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/trace_test_env.rs` | 1 | 46 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/ts_era.rs` | 1 | 65 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/types.rs` | 1 | 278 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/update_prepare.rs` | 1 | 990 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/update_restore.rs` | 1 | 1657 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/update_roster.rs` | 1 | 664 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/update_stop.rs` | 1 | 257 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/user_bash.rs` | 1 | 1596 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/util.rs` | 1 | 154 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/worker.rs` | 1 | 1100 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/worker/` | 36 | 17863 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/worker_resume_settings_tests.rs` | 1 | 233 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/src/worker_stderr.rs` | 1 | 415 | out of domain: local session daemon, worker supervision, ACP, session store | I+S (module docs, topic sweep) |
| `crates/pa-daemon/testdata/` | 28 | 6955 | data: ACP traces and golden transcripts | E+S |
| `crates/pa-daemon/tests/` | 85 | 41849 | tests: daemon end-to-end and supervisor | E+S |
| `crates/pa-models/Cargo.toml` | 1 | 31 | build: crate manifest | E+I |
| `crates/pa-models/README.md` | 1 | 71 | governance: crate scope | I |
| `crates/pa-models/src/bundled.rs` | 1 | 203 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/cache.rs` | 1 | 526 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/chain.rs` | 1 | 539 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/compat.rs` | 1 | 307 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/fetch.rs` | 1 | 222 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/lib.rs` | 1 | 22 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/offline.rs` | 1 | 41 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/pinning.rs` | 1 | 245 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/prime_inference.rs` | 1 | 1150 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/schema.rs` | 1 | 370 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/src/transports.rs` | 1 | 65 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-models/tests/` | 8 | 31478 | out of domain: model catalog fetch and cache | I+S |
| `crates/pa-telemetry/Cargo.toml` | 1 | 25 | build: crate manifest | E+I |
| `crates/pa-telemetry/README.md` | 1 | 69 | governance: crate scope | I |
| `crates/pa-telemetry/src/catalog.rs` | 1 | 1550 | other | E+I |
| `crates/pa-telemetry/src/client.rs` | 1 | 854 | other | E+I |
| `crates/pa-telemetry/src/env.rs` | 1 | 34 | other | E+I |
| `crates/pa-telemetry/src/event.rs` | 1 | 76 | other | E+I |
| `crates/pa-telemetry/src/events.rs` | 1 | 278 | other | E+I |
| `crates/pa-telemetry/src/install_id.rs` | 1 | 391 | other | E+I |
| `crates/pa-telemetry/src/lib.rs` | 1 | 257 | other | E+I |
| `crates/pa-telemetry/src/platform.rs` | 1 | 377 | other | E+I |
| `crates/pa-telemetry/src/properties.rs` | 1 | 144 | other | E+I |
| `crates/pa-telemetry/src/rename.rs` | 1 | 192 | other | E+I |
| `crates/pa-telemetry/src/sink.rs` | 1 | 36 | other | E+I |
| `crates/pa-telemetry/src/sinks/` | 5 | 486 | other | E+I |
| `crates/pa-telemetry/src/time.rs` | 1 | 85 | other | E+I |
| `crates/pa-telemetry/tests/` | 1 | 243 | other | E+I |
| `crates/pa-tui/Cargo.toml` | 1 | 39 | build: crate manifest | E+I |
| `crates/pa-tui/README.md` | 1 | 39 | governance: crate scope | I |
| `crates/pa-tui/examples/mcp_view_parity_frames.rs` | 1 | 66 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/examples/wrap_diff.rs` | 1 | 57 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/agents_view.rs` | 1 | 1250 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/agents_view/` | 27 | 8206 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/agents_view_forest.rs` | 1 | 113 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/agents_view_forest/` | 5 | 2265 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/agents_view_search.rs` | 1 | 487 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/agents_view_state.rs` | 1 | 1246 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/altscreen.rs` | 1 | 81 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/ansi.rs` | 1 | 200 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/app.rs` | 1 | 331 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/auth_panel.rs` | 1 | 676 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/auth_panel/` | 3 | 1325 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/autocomplete.rs` | 1 | 994 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/autocomplete/` | 3 | 2327 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/autolink.rs` | 1 | 143 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/bash_bang.rs` | 1 | 219 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/bash_card.rs` | 1 | 402 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/bash_view.rs` | 1 | 743 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/bash_view/` | 2 | 1415 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/bin/` | 1 | 130 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/branch.rs` | 1 | 251 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/browser.rs` | 1 | 83 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/chat.rs` | 1 | 593 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/chat/` | 2 | 978 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/chat_slash.rs` | 1 | 263 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/choice_picker.rs` | 1 | 183 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/chrome.rs` | 1 | 855 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/chrome/` | 1 | 843 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/click_dispatch.rs` | 1 | 107 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/client_auth.rs` | 1 | 257 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/client_settings.rs` | 1 | 236 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/clipboard.rs` | 1 | 529 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/clipboard_image.rs` | 1 | 342 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/code_preview/` | 5 | 1289 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/compaction_row.rs` | 1 | 657 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/config_selector.rs` | 1 | 875 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/confirm.rs` | 1 | 172 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/custom_message/` | 8 | 3580 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/daemon_client.rs` | 1 | 860 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/daemon_client/` | 2 | 845 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/daemon_reconnect.rs` | 1 | 256 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/direct_transport.rs` | 1 | 668 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/editor/` | 12 | 5023 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/effort_picker.rs` | 1 | 110 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/enhanced_keys.rs` | 1 | 771 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/error_summary.rs` | 1 | 229 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/exit_guard.rs` | 1 | 439 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/exit_restore.rs` | 1 | 198 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/export_share.rs` | 1 | 280 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/external_editor.rs` | 1 | 89 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/factory_view.rs` | 1 | 957 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/factory_view/` | 2 | 2401 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/fuzzy.rs` | 1 | 157 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/goal_surface.rs` | 1 | 590 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/heartbeats_picker.rs` | 1 | 624 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/heartbeats_picker/` | 4 | 1465 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/hotkeys.rs` | 1 | 237 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/hyperlinks.rs` | 1 | 725 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/image_component.rs` | 1 | 66 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/image_load.rs` | 1 | 158 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/image_markers.rs` | 1 | 127 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/incident_notice_tests.rs` | 1 | 398 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/incident_notices.rs` | 1 | 516 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/info_commands.rs` | 1 | 338 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/info_commands/` | 2 | 1547 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/info_panel.rs` | 1 | 448 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/input.rs` | 1 | 960 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/interactive.rs` | 1 | 493 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/interactive/` | 6 | 4155 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/keybindings.rs` | 1 | 641 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/keybindings/` | 2 | 918 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/keys.rs` | 1 | 694 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/lib.rs` | 1 | 157 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/markdown.rs` | 1 | 1140 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/markdown/` | 3 | 2632 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/markdown_table.rs` | 1 | 577 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/mcp_view.rs` | 1 | 666 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/mcp_view/` | 2 | 1086 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/menu_panel.rs` | 1 | 718 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/model_picker/` | 6 | 2317 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/mouse.rs` | 1 | 309 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/mouse_tracking.rs` | 1 | 83 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/new_session_command.rs` | 1 | 192 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/onboarding.rs` | 1 | 927 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/onboarding_choice.rs` | 1 | 324 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/onboarding_flow.rs` | 1 | 649 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/osc133.rs` | 1 | 136 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/osc52.rs` | 1 | 69 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/prompt_highlight.rs` | 1 | 943 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/prompt_stash.rs` | 1 | 298 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/provider_auth.rs` | 1 | 923 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/queued.rs` | 1 | 520 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/queued/` | 1 | 1081 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/search_input.rs` | 1 | 778 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/selection.rs` | 1 | 1118 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/sequence_guard.rs` | 1 | 684 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/sequence_guard/` | 1 | 948 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/session.rs` | 1 | 483 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/session_open_error.rs` | 1 | 516 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/session_ui.rs` | 1 | 794 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/session_ui/` | 17 | 11121 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/settings_menu/` | 3 | 1855 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/side_question.rs` | 1 | 456 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/snapshot.rs` | 1 | 575 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/snapshot/` | 4 | 3248 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/subagents.rs` | 1 | 566 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/suspend.rs` | 1 | 259 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/terminal_image.rs` | 1 | 352 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/theme.rs` | 1 | 1097 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/toast/` | 2 | 636 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/tool_card/` | 9 | 3654 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/traces.rs` | 1 | 660 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/tree_display.rs` | 1 | 392 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/tree_list.rs` | 1 | 911 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/tree_list/` | 2 | 705 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/tree_nodes.rs` | 1 | 287 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/tree_selector.rs` | 1 | 879 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/update_command.rs` | 1 | 79 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/update_restart_wait.rs` | 1 | 471 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/user_message_selector.rs` | 1 | 244 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/view.rs` | 1 | 773 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/view/` | 17 | 7591 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/width.rs` | 1 | 727 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/src/width/` | 2 | 309 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/tests/` | 50 | 21975 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-tui/themes/theme-schema.json` | 1 | 368 | out of domain: terminal UI | I+S (module docs, topic sweep); no Arabic, citation, retrieval or billing content (S) |
| `crates/pa-types/Cargo.toml` | 1 | 90 | build: crate manifest | E+I |
| `crates/pa-types/README.md` | 1 | 66 | governance: crate scope | R |
| `crates/pa-types/src/ai/` | 5 | 1564 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/compaction.rs` | 1 | 8 | overlap: compaction threshold vocabulary | R (full, 7 lines) |
| `crates/pa-types/src/daemon/` | 15 | 4997 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/goal.rs` | 1 | 96 | overlap: goal vocabulary | I+S |
| `crates/pa-types/src/incident/` | 6 | 2222 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/lib.rs` | 1 | 103 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/memory_release.rs` | 1 | 36 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/platform/` | 8 | 2447 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/session.rs` | 1 | 737 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/skill_blocks.rs` | 1 | 134 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/slash_commands.rs` | 1 | 334 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/themes.rs` | 1 | 41 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/src/usage.rs` | 1 | 173 | overlap: usage vocabulary | I+S |
| `crates/pa-types/tests/` | 7 | 548 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/themes/dark.json` | 1 | 95 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/themes/light.json` | 1 | 94 | out of domain: shared wire vocabulary | I+S |
| `crates/pa-types/themes/prime.json` | 1 | 96 | out of domain: shared wire vocabulary | I+S |
| `deny.toml` | 1 | 65 | overlap: advisory, licence and source policy | R in full |
| `docs/daily-stats.md` | 1 | 74 | out of domain: legacy upgrade evidence | E+I |
| `docs/legacy-release-inventory.json` | 1 | 355 | out of domain: legacy upgrade evidence | E+I |
| `docs/legacy-upgrade-contract.md` | 1 | 218 | out of domain: legacy upgrade evidence | E+I |
| `docs/legacy-upgrade-evidence.md` | 1 | 148 | out of domain: legacy upgrade evidence | E+I |
| `install-rust.sh` | 1 | 3274 | out of domain: release and installers | E+S |
| `install.ps1` | 1 | 929 | out of domain: release and installers | E+S |
| `packaging/homebrew/Casks/prime-agent.rb` | 1 | 36 | out of domain: release and installers | E+S |
| `packaging/homebrew/Formula/prime-agent.rb` | 1 | 49 | out of domain: release and installers | E+S |
| `prime-agent-runtime/pyproject.toml` | 1 | 20 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/__init__.py` | 1 | 745 | out of domain: RLM spawn/collect API | I (def/class index); S |
| `prime-agent-runtime/src/rlm/_winjob.py` | 1 | 379 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/bash.py` | 1 | 1310 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/factory.py` | 1 | 4988 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/harness.py` | 1 | 1382 | overlap: harness store (refinement state) | I (def/class index); S |
| `prime-agent-runtime/src/rlm/machines/` | 3 | 368 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/mcp.py` | 1 | 1155 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/mcp_base.py` | 1 | 338 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/repl.md` | 1 | 189 | out of domain: REPL wire protocol | R lines 1-60 of 11,190 bytes |
| `prime-agent-runtime/src/rlm/repl.py` | 1 | 1761 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/src/rlm/skill.py` | 1 | 38 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `prime-agent-runtime/test/` | 10 | 17796 | tests: runtime | E+S |
| `prime-agent-runtime/uv.lock` | 1 | 793 | out of domain: persistent Python REPL runtime (RLM) | R repl.md 1-60; I (def/class index) of __init__.py, harness.py; S rest |
| `scripts/ci_pr_crates.py` | 1 | 145 | overlap: CI touched-crate selection | I+S |
| `scripts/ci_test_shard.py` | 1 | 361 | overlap: CI stable-hash test sharding | R lines 1-80 of its docstring and usage; I rest |
| `scripts/ci_test_shard_summary.py` | 1 | 324 | overlap: CI shard audit | I+S |
| `scripts/daily_stats.py` | 1 | 223 | out of domain: parity and stats scripts | I+S |
| `scripts/generate-catalog-fixture.py` | 1 | 81 | out of domain: parity and stats scripts | I+S |
| `scripts/package_release.py` | 1 | 428 | out of domain: parity and stats scripts | I+S |
| `scripts/release/` | 34 | 7880 | out of domain: release and installers | E+S |
| `scripts/review_*parity*` | 46 | 8918 | out of domain: parity and stats scripts | I+S |
| `scripts/test_ci_pr_crates.py` | 1 | 162 | tests | I |
| `scripts/test_ci_test_shard.py` | 1 | 257 | tests | I |
| `scripts/test_ci_test_shard_summary.py` | 1 | 219 | tests | I |
| `scripts/test_daily_stats.py` | 1 | 246 | out of domain: parity and stats scripts | I+S |
| `skills/.gitignore` | 1 | 3 | out of domain: skill (.gitignore) | R SKILL.md in full; python package I+S |
| `skills/agent-message/` | 3 | 159 | overlap: skill (agent-message) | R SKILL.md in full; python package I+S |
| `skills/agent-observe/` | 3 | 125 | overlap: skill (agent-observe) | R SKILL.md in full; python package I+S |
| `skills/attach-image/` | 4 | 331 | overlap: skill (attach-image) | R SKILL.md in full; python package I+S |
| `skills/compact/` | 3 | 100 | overlap: skill (compact) | R SKILL.md in full; python package I+S |
| `skills/edit/` | 4 | 114 | overlap: skill (edit) | R SKILL.md in full; python package I+S |
| `skills/factory/` | 1 | 58 | out of domain: skill (factory) | R SKILL.md in full; python package I+S |
| `skills/goal/` | 3 | 118 | overlap: skill (goal) | R SKILL.md in full; python package I+S |
| `skills/mcp/` | 1 | 85 | out of domain: skill (mcp) | R SKILL.md in full; python package I+S |
| `skills/prime-intellect/` | 5 | 330 | out of domain: skill (prime-intellect) | R SKILL.md in full; python package I+S |
| `skills/refine/` | 3 | 112 | overlap: skill (refine) | R SKILL.md in full; python package I+S |
| `skills/rlm-heartbeat/` | 3 | 176 | overlap: skill (rlm-heartbeat) | R SKILL.md in full; python package I+S |
| `skills/skill-creator/` | 2 | 216 | overlap: skill (skill-creator) | R SKILL.md in full; python package I+S |
| `skills/websearch/` | 4 | 243 | overlap: skill (websearch) | R SKILL.md in full; python package I+S |
| `vendor/crossterm/` | 50 | 11618 | vendored third-party terminal library | E |
### 3.2 AI-Scientist (`9d1304c0bc58d3c730a1f52c4fd22f21b98b9dce`)

| Unit | Files | Lines | Classification | Method |
|---|---:|---:|---|---|
| `.gitignore` | 1 | 172 | build | E |
| `LICENSE` | 1 | 202 | licence: Apache-2.0 (fork); upstream relicensed after fork point | R head; X git merge-base: fork HEAD 9d1304c is an ancestor of SakanaAI/AI-Scientist main 1de1dbc, 61 commits behind (110 files, 38,514 insertions); upstream licence commits 2906fcb and 545c53b listed |
| `README.md` | 1 | 295 | governance | R lines 1-150 |
| `ai_scientist/__init__.py` | 1 | 1 | empty | E |
| `ai_scientist/fewshot_examples/132_automated_relational.json` | 1 | 3 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/132_automated_relational.pdf` | 1 | 0 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/132_automated_relational.txt` | 1 | 1191 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/2_carpe_diem.json` | 1 | 3 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/2_carpe_diem.pdf` | 1 | 0 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/2_carpe_diem.txt` | 1 | 1036 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/attention.json` | 1 | 3 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/attention.pdf` | 1 | 0 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/fewshot_examples/attention.txt` | 1 | 663 | data: few-shot paper + review | D keys of attention.json; S |
| `ai_scientist/generate_ideas.py` | 1 | 552 | overlap: idea generation, Semantic Scholar novelty loop | R in full (551 lines) |
| `ai_scientist/llm.py` | 1 | 239 | overlap: provider wrappers, backoff, JSON-between-markers extraction | R in full (238 lines) |
| `ai_scientist/perform_experiments.py` | 1 | 167 | out of domain: executes LLM-edited experiment code | R in full (166 lines) |
| `ai_scientist/perform_review.py` | 1 | 396 | overlap: LLM paper reviewer (ensemble, reflection, meta-review) | R in full (395 lines) |
| `ai_scientist/perform_writeup.py` | 1 | 632 | overlap: LaTeX writeup, citation loop, structural checks | R in full (631 lines) |
| `data/enwik8/prepare.py` | 1 | 75 | out of domain: dataset preparation | I |
| `data/shakespeare_char/prepare.py` | 1 | 69 | out of domain: dataset preparation | I |
| `data/shakespeare_char/readme.md` | 1 | 10 | out of domain: dataset preparation | I |
| `data/text8/prepare.py` | 1 | 76 | out of domain: dataset preparation | I |
| `docs/` | 4 | 0 | out of domain: images | E |
| `example_papers/adaptive_dual_scale_denoising.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/adaptive_dual_scale_denoising/` | 37 | 16550 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/data_augmentation_grokking.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/data_augmentation_grokking/` | 121 | 16797 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/dual_expert_denoiser.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/dual_expert_denoiser/` | 41 | 16301 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/gan_diffusion.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/gan_diffusion/` | 36 | 12886 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/grid_based_noise_adaptation.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/grid_based_noise_adaptation/` | 356 | 19040 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/layerwise_lr_grokking.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/layerwise_lr_grokking/` | 105 | 15455 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/mdl_grokking_correlation.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/mdl_grokking_correlation/` | 134 | 17374 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/multi_style_adapter.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/multi_style_adapter/` | 74 | 20792 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/rl_lr_adaptation.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/rl_lr_adaptation/` | 73 | 15351 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/weight_initialization_grokking.pdf` | 1 | 0 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `example_papers/weight_initialization_grokking/` | 120 | 17037 | data: generated example paper (pdf, latex, figures, logs) | E+S; PDFs not text-extracted (unverified) |
| `experimental/Dockerfile` | 1 | 89 | out of domain: container recipe | E+I |
| `experimental/launch_oe_scientist.py` | 1 | 449 | out of domain: open-ended driver | R lines 1-60 of 448; I |
| `launch_scientist.py` | 1 | 443 | out of domain: pipeline driver (GPU workers) | R in full (442 lines) |
| `requirements.txt` | 1 | 18 | build | R in full |
| `review_ai_scientist/diffusion/` | 4 | 111 | data: generated-paper review ratings | D header columns identical to the reviewer schema |
| `review_ai_scientist/grokking/` | 4 | 104 | data: generated-paper review ratings | D header columns identical to the reviewer schema |
| `review_ai_scientist/manual_papers/` | 1 | 13 | data: generated-paper review ratings | D header columns identical to the reviewer schema |
| `review_ai_scientist/nanoGPT/` | 4 | 82 | data: generated-paper review ratings | D header columns identical to the reviewer schema |
| `review_ai_scientist/paper_figures.ipynb` | 1 | 352 | out of domain: figures | I |
| `review_ai_scientist/parsed_ai_papers/` | 10 | 5375 | data: generated-paper review ratings | D header columns identical to the reviewer schema |
| `review_ai_scientist/run_ai_reviews.ipynb` | 1 | 1344 | out of domain: notebook | I |
| `review_iclr_bench/iclr_analysis.py` | 1 | 489 | overlap: reviewer benchmark driver | R lines 1-80; I rest |
| `review_iclr_bench/iclr_parsed/` | 1019 | 1601626 | data: 1,019 parsed ICLR paper texts (71 MB) | D size range 16,649 to 221,529 bytes; X 500 of 1,019 ids match ratings_subset.tsv; head of one file read; third-party paper licences unverified |
| `review_iclr_bench/llm_reviews/claude-3-5-sonnet-20240620_temp_0_1_reflect_5_ensemble_5_pages_all.csv` | 1 | 502 | data: 500 stored LLM reviews (one config) | D header; X accuracy, balanced accuracy, F1, AUC vs decision (500 ids matched to ratings_subset.tsv) |
| `review_iclr_bench/llm_reviews/gpt-4o-2024-05-13_temp_0_1_fewshot_1_reflect_5_ensemble_5_pages_all.csv` | 1 | 502 | data: 500 stored LLM reviews (one config) | D header; X accuracy, balanced accuracy, F1, AUC vs decision (500 ids matched to ratings_subset.tsv) |
| `review_iclr_bench/llm_reviews/gpt-4o-2024-05-13_temp_0_1_pages_all.csv` | 1 | 502 | data: 500 stored LLM reviews (one config) | D header; X accuracy, balanced accuracy, F1, AUC vs decision (500 ids matched to ratings_subset.tsv) |
| `review_iclr_bench/llm_reviews/gpt-4o-2024-05-13_temp_0_1_reflect_5_ensemble_5_pages_all.csv` | 1 | 502 | data: 500 stored LLM reviews (one config) | D header; X accuracy, balanced accuracy, F1, AUC vs decision (500 ids matched to ratings_subset.tsv) |
| `review_iclr_bench/llm_reviews/gpt-4o-2024-05-13_temp_0_1_reflect_5_pages_all.csv` | 1 | 502 | data: 500 stored LLM reviews (one config) | D header; X accuracy, balanced accuracy, F1, AUC vs decision (500 ids matched to ratings_subset.tsv) |
| `review_iclr_bench/llm_reviews/gpt-4o-mini-2024-07-18_temp_0_1_fewshot_1_reflect_5_ensemble_5_pages_all.csv` | 1 | 502 | data: 500 stored LLM reviews (one config) | D header; X accuracy, balanced accuracy, F1, AUC vs decision (500 ids matched to ratings_subset.tsv) |
| `review_iclr_bench/paper_figures.ipynb` | 1 | 1548 | out of domain: figures | I |
| `review_iclr_bench/ratings_subset.tsv` | 1 | 502 | data: 500 papers x human ratings + decision | D header and rows; X metrics (184 accept, base rate 0.368) |
| `templates/2d_diffusion/` | 13 | 6687 | out of domain: ML experiment template (2d_diffusion): training code, plots, LaTeX style, seed ideas | I+S; ideas.json/prompt.json keys read (nanoGPT) |
| `templates/grokking/` | 10 | 4646 | out of domain: ML experiment template (grokking): training code, plots, LaTeX style, seed ideas | I+S; ideas.json/prompt.json keys read (nanoGPT) |
| `templates/nanoGPT/` | 11 | 4925 | out of domain: ML experiment template (nanoGPT): training code, plots, LaTeX style, seed ideas | I+S; ideas.json/prompt.json keys read (nanoGPT) |
| `templates/nanoGPT_lite/` | 11 | 4921 | out of domain: ML experiment template (nanoGPT_lite): training code, plots, LaTeX style, seed ideas | I+S; ideas.json/prompt.json keys read (nanoGPT) |

### 3.3 Eulen units examined to fix target points (`6e97525fdd88f49730d69082d7fad23a363eec60`)

| Unit | Classification | Method |
|---|---|---|
| `CLAUDE.md` | governance | R in full |
| `EULEN_BACKEND_ARCHITECTURE.md` | governing architecture | R lines 1-200, 548-634, 1350-1466, 2441-2462, 2536-2646, 3275-3400; X grep for section headings and decision tags |
| `OPERATIONS.md` | evidence log | R lines 1232-1244 |
| `README.md` | overview | R lines 136-146 |
| `eulen/chat/compaction.py` | compaction | R in full; X AST sweep for callers |
| `eulen/chat/turn.py` | chat turn | R lines 340-470, 850-1060, 1254-1335 |
| `eulen/chat/runtime.py` | wiring | X grep (lines 30, 77, 184) |
| `eulen/inference/client.py` | provider client | R in full (887 lines); X probes R9, R10 |
| `eulen/inference/structured.py` | structured output | R in full (313 lines) |
| `eulen/inference/context.py` | assembler | X grep (lines 247, 439-447, 466-560, 684) |
| `eulen/agent/stopcondition.py`, `toolloop.py`, `scheduling.py` | agentic guards | R in full |
| `eulen/agent/skills.py` | skills | R lines 1-200 |
| `eulen/agent/research_tools.py` | tools | X grep (lines 70-79, 117-129, 232) |
| `eulen/workspace/writer_content.py` | writer model | R lines 1-120 |
| `eulen/analytics/outbox.py` | outbox | R imports and `record` signature (lines 31-44, 170-173) |
| `eulen/accounts/identity.py` | JWT verification | R lines 160-262 |
| `eulen/memory/lifecycle.py`, `eulen/knowledge/routing.py` | structured schemas | R lines 160-215 and 160-230 |
| `config/base.py` | settings | X grep (lines 341-359, 389-397, 625) |
| `.github/workflows/ci.yml` | CI | R lines 54-120, 158-164; X grep for permissions, timeouts, concurrency |
| `.pre-commit-config.yaml`, `pyproject.toml` | tooling | X grep (audit/licence terms); R `pyproject.toml` lines 1-120, 283-300, 360-420, 490-545 |
| `uv.lock` | resolved graph | X `uv export` (117 deployed, 298 all-group pins) |
| `eval/thinking/runs/*.jsonl` | measured turns | D 1,091 rows; X output-token maxima by effort |
| `eval/memory/v1/evidence/extraction-*.jsonl` | measured extraction | D 2,064 rows, 172 fallback rows |
| `eval/launch/load_test_256k/responses.jsonl` | measured responses | D 240 rows, finish reasons |
| `eulen/` (all 295 files) | production code | X `vulture` run (F3); X textual sweep for `mcp`, subprocess/exec terms, `finish_reason`, compaction callers |
| `origin/claude/harbor-framework-evaluation:mooring/harbor.md` | prior evaluation | R lines 1-140 (format) |

### 3.4 Executed commands and outputs

| Id | What was executed | Output recorded above |
|---|---|---|
| X1 | `uv sync --frozen` in the worktree; Python 3.13.16 | environment of the header table |
| X2 | `uv export --frozen --no-hashes --no-emit-project --no-dev` and `--all-groups`; `pip-audit -r ... --no-deps --disable-pip -s pypi` (pip-audit 2.10.1) | F1 |
| X3 | `pip-licenses` 5.5.5 over a clean environment installed from the deployed export; PyPI JSON query for 298 pins | F2 |
| X4 | `vulture` 2.16 over `eulen/` at 60% with and without decorator ignores; textual reference sweep; seeded sample of 20 | F3 |
| X5 | Local asyncio server sending `[DONE]` with the body held open; `InferenceClient.stream` | R9 |
| X6 | Same server splitting a multibyte character across two HTTP chunks | R10 |
| X7 | Output-token maxima per wire effort over `eval/thinking/runs/*.jsonl`; extraction rows over `eval/memory/v1/evidence/extraction-*.jsonl` | R11, R12 |
| X8 | `ais_bench.py`: accuracy, balanced accuracy, F1 and AUC of 6 stored review files against `ratings_subset.tsv` | R29 |
| X9 | `git merge-base --is-ancestor`, `git rev-list --count`, `git diff --stat` between the fork and `SakanaAI/AI-Scientist` main | R38, header |
| X10 | AST sweep of `eulen/` for imports and calls of `eulen.chat.compaction` and keyword arguments of `assemble` | R7 |
| X11 | `json_repair.repair_json` on truncated JSON strings validated by a Pydantic model | not used in any item |

### 3.5 Unverified

- prime-agent Rust workspace was not compiled, tested or run; every statement about its behaviour comes from reading source, module docs and tests' names.
- Rows with method `I+S` (most of `crates/pa-tui`, `pa-cli`, `pa-daemon`, `pa-types`, `pa-models`, `pa-telemetry`, non-overlap `pa-core` and `pa-ai` modules, 1,274 `.rs` files overall) were classified from module docs and sweeps, not read in full.
- `crates/pa-core/src/session_engine/provider_retry.rs` lines 260-921, `compaction.rs` rows other than the lines named, `goals.rs` lines 330-717, `refinement/` beyond the lines named, `skills/` beyond `mod.rs` lines 1-260, and `ci.yml` lines 200-518 were not read.
- AI-Scientist PDFs (20 in `example_papers`, 4 in `ai_scientist/fewshot_examples`) and 435 PNG figures were not opened; `.ipynb` notebooks were indexed only.
- Licence terms of the 1,019 ICLR paper texts are not stated in the repository and were not checked elsewhere.
- Advisory data are those returned by the PyPI JSON service on 2026-10-16; `api.osv.dev` was refused (403) so no second database was consulted; the reachability of each advisory from Eulen code was not assessed in this file; the scan has not been run on a GitHub Actions runner.
- `pip-licenses` and PyPI metadata report what each package declares; no licence file was read for the 17 flagged and 8 empty entries.
- The 17 callables of F3 that are referenced by name elsewhere were not individually verified as live (dynamic attribute use not traced).
- DeepInfra behaviour (stream termination, idempotency headers, `finish_reason` frequency) was not observed live; R9 to R12 rest on Eulen's client with a local server and on recorded evaluation data.
- The Actions API run history of Eulen was not read; the CI minutes attributable to non-code commits (R24) are unmeasured.
- The full Eulen test suite was not run; PostgreSQL with pgvector is not installed in this environment, so database-backed tests did not execute.
