# Appraisal: Leonxlnx/unlazy

Source: https://github.com/Leonxlnx/unlazy, commit `16671491f6679ad9378f52604d3bc2415b4120c7` (2026-09-03), cloned with `--depth 50`.
Our base: `origin/main` at `6e97525fdd88f49730d69082d7fad23a363eec60`.
Source license: MIT (`LICENSE:1`). Our repository carries no `LICENSE*` file at its root and `pyproject.toml` has no `license` field.
Source nature: an agent-workflow skill (`SKILL.md`) plus zero-dependency Node scripts (`package.json:11`, `"node": ">=16"`); version `2.1.0`, `"private": true` (`package.json:3-4`), "not identified here as a tagged GitHub release" (`README.md:15`).
Environments used: source tests and tools on Node v22.22.0; our code on Python 3.13.16 from `uv sync --frozen` against `uv.lock` (declared `requires-python = ">=3.13,<3.14"`, `pyproject.toml`).
`[DECIDED]` / `[OPEN]` tags were read in `EULEN_BACKEND_ARCHITECTURE.md` (lines 31-35 define the tags). `AIMWARE_CONCEPT.md`, which `CLAUDE.md` §1 and `EULEN_BACKEND_ARCHITECTURE.md:12` cite as the source of decided items, is not present in this repository.

## 1. Findings

None proven.

No source unit met the proof standard (a measurable optimization, better UX, or a new feature with demonstrated value, shown by executed output, benchmark, or a traced code path in our project). Every candidate is recorded in section 2 with its proof of rejection.

## 2. Rejected

Test used for each row: (a) does the source unit have a consumer in our project, shown by a traced path; (b) is a gain over what our project already does demonstrated by executed output or a traced path; (c) does it conflict with `CLAUDE.md` or a `[DECIDED]` item. No row closes an `[OPEN]` item.

| # | Source unit (file:line) | Target considered | Proof of rejection |
|---|---|---|---|
| R1 | Whole skill adopted as is: `SKILL.md`, `scripts/*.mjs`, `agents/openai.yaml` | Developer-agent workflow for this repository | (b) `README.md:210`: the research "does not prove that unlazy produces a fixed improvement"; `research/validation-protocol.md:12,14`: the only comparison "cannot be independently reproduced or audited" and is "design provenance only". The source's tests (188 of 188) validate its own software only (`research/validation-protocol.md` final section). No measurement of an effect on this repository exists. (a) `.gitignore:6` ignores `.claude/`, so a skill cannot be carried by this repository; `.github/workflows/*.yml` contain no Node setup (the only `node` match is the word in `ci.yml:65`, "pytest paths or node ids"). (c) `SKILL.md:62`, "Apply low-cost polish, then repeat until a full improvement pass finds nothing", conflicts with `CLAUDE.md:72` ("Don't 'improve' adjacent code") and `CLAUDE.md:150-151` ("No unsolicited ... improvements"). |
| R2 | Ledger grammar and parser: `scripts/lib/gates.mjs:236-433`, `references/gates.md` | A claim-to-command ledger for our reports | (a) No consumer: our project asserts report claims through pytest, e.g. `tests/eulen/analytics/test_activity.py:81-92` (`group_d_activities`) derives the expected enum from `EULEN_BACKEND_ARCHITECTURE.md` and `:95-100` asserts equality. (b) No executed or traced failure of that mechanism. The only drift incident located, `MERGE_RECONCILIATION.md` ("Stale figures in `metering.py` ... replaced with drift-proof prose"), is already resolved, and nothing shows a ledger would have prevented it. |
| R3 | Definition-bound automatic evidence: `gates.mjs:445-494`, `gate-check.mjs:812-822` | Evidence sealing in `tools/evidence.py` | (b) `tools/evidence.py:99-121` already seals every dataset with per-file SHA-256 in `manifest.json` and a `SHA256SUMS` file written last; `tools/capacity_sim/evidence.py` and `tests/tools/test_capacity_sim_evidence.py` verify committed evidence. The source digest hashes a `CHECK`/`EXPECT`/`CWD` triple (`gates.mjs:445-455`), a structure our project has no counterpart for. `references/gates.md` itself states the digest "is unkeyed ... not authenticity or tamper proof". |
| R4 | Approval store and `--reverify`: `gate-check.mjs:373-519,726-868` | `tools/` subprocess users (`tools/capacity_sim/run.py:184`, `tools/economics_calibration.py:56`, `tools/load_test.py:63`, `tools/free_stack_provenance.py:32`, `tools/identity_bakeoff/dockerx.py:18`) | (a) The source approves shell strings read from a ledger file (`gate-check.mjs:684-691` passes `task.gate.check` to `scripts/lib/check-supervisor.mjs:16`, `spawn(command, { shell })`); the located subprocess call in `tools/capacity_sim/run.py:184-191` takes a fixed argv list built in code (`[sys.executable, *arguments]`). No file-supplied command string has a consumer. Source `SECURITY.md` states its "safety boundary is explicit review and approval, not command sandboxing". |
| R5 | Ledger lint heuristics: `gate-lint.mjs:109-202` | None | (a) Operates only on the source's own ledger grammar (`parseGates`, `gate-lint.mjs:154`); no such ledger exists in our project. Executed on a scratch ledger it emitted three advisory warnings and exit 0 (see ledger L-exec). |
| R6 | Disposable-worker regex budget: `gate-check.mjs:531-596`, `scripts/lib/regex-worker.mjs:1-9` | Python regex use in `eulen/`, `tools/`, `config/`, `economics/` | (a) AST scan of all four trees found 89 `re.<func>(pattern, ...)` calls; 82 take a string literal; the 7 others (`eulen/knowledge/citations.py:110`, `eulen/knowledge/external/decode.py:44`, `eulen/knowledge/external/pdf.py:177`, `eulen/knowledge/external/sanitize.py:670`, `:689`, `eulen/workspace/diagrams.py:492`, `tools/model_experience.py:71`) are a bytes literal (`decode.py:44`), f-strings over module constants (`citations.py:110` over `_MARK_PATTERN`/`_PAGE_PREFIXES`, `citations.py:103,108`), a character class from numeric code-point ranges (`pdf.py:177`), the sorted constant `_PROTECTED_ORDER` (`sanitize.py:669-670`), or `re.escape(...)` of an internal key or markdown fence marker (`sanitize.py:689`, `diagrams.py:492`, `model_experience.py:71`). No call compiles a caller-supplied pattern, so the source's threat (an untrusted pattern hanging the matcher) has no path in our code. Mechanism is Node `worker_threads`, not portable to Python. |
| R7 | Terminal-control and bidi stripping: `gate-check.mjs:75-84`, `gate-lint.mjs:44-71`, `dispatch-check.mjs:22-50` | `eulen/observability/logging.py` | (b) Executed probe (`JsonFormatter.format` on a record whose argument contained `\n`, a forged JSON fragment and `\x1b[31m`): one output line; no raw ESC; no raw newline; the line parses back to the original message. The sink is `json.dumps(..., ensure_ascii=False)` at `logging.py:149`, so the newline and escape-sequence classes the source strips are already closed there. |
| R8 | Atomic write and file lock: `gates.mjs:696-729,766-824` | `tools/evidence.py:_write_json` (`:138-146`) and product code | (a) The product's atomicity needs are Redis/Postgres operations (`eulen/accounts/buckets.py`, `eulen/inference/admission.py`, `eulen/data/scheduling.py`), not local files. (b) No traced path in which a partial write to a committed evidence file was consumed. |
| R9 | Ownership leases and glob overlap: `gates.mjs:509-553,864-952` | `eulen/data/scheduling.py` | (a) `eulen/data/scheduling.py:12-17` already implements durable rows, atomic claim, a dispatcher-death-safe lease and an idempotency key for jobs. The source leases coordinate repository paths between cooperating agent processes ("not write isolation", `references/parallel.md`); no repository-path ownership mechanism has a consumer in our project. |
| R10 | Native dispatch waves: `scripts/lib/dispatch.mjs:1-293`, `scripts/dispatch-check.mjs`, `references/dispatch.md` | None | (a) Records launches of host coding agents (Codex `spawn_agent`, Claude Code `Agent`); the product contains no such host. Source `references/dispatch.md` final section: it "does not prove worker honesty, exact CPU overlap, filesystem isolation". |
| R11 | Stop-hook no-progress guard (semantic hash, release after six blocks): `scripts/stop-hook.mjs:263-341` | `eulen/agent/toolloop.py` | (b) `eulen/agent/toolloop.py:35-41` and `:96-139` already provide a repeat guard keyed on canonicalised call identity, a per-tool opt-out, and a round ceiling (module docstring `:12`); §14.4 is cited as the governing spec. `eulen/agent/stopcondition.py` (§12.3, §32.47) is a separate Deep Research stop signal and its weights are held in configuration. The source guard operates on gate-file state of a coding session, a different object. |
| R12 | Process-tree termination: `scripts/lib/process-tree.mjs:1-161`, `check-supervisor.mjs` | `tools/capacity_sim/run.py:180-209` (`start`, `stop`) | (a) Our counterpart starts one process per role with `start_new_session=True` and stops with SIGTERM, a grace wait, then `kill()`. A descendant that would outlive that stop has no traced path: every role is a single interpreter (`run.py:78-83`, `-m eulen.worker`, `-m eulen.scheduler`), and `grep` for `multiprocessing`, `ProcessPool`, `fork` and `--workers` in `tools/capacity_sim/` returns nothing. Source unit is Node/Windows-specific. |
| R13 | Hook installer: `scripts/install-hooks.mjs:1-205` | None | (a) Edits `.claude/settings*.json`; `.gitignore:6` ignores `.claude/`. |
| R14 | Depth Tree method, four-pass loop, contract inventory: `SKILL.md:57-62`, `references/method.md`, `references/orchestration.md`, `templates/PLAN.md` | `CLAUDE.md` §4, §8.6 | (c) `SKILL.md:62` conflicts with `CLAUDE.md:72,150-151` (see R1). (b) `CLAUDE.md` §4 "Goal-driven execution" and §8.6 "Read → Understand → Verify → Plan → Implement → Test → Re-verify" already require verifiable goals and re-verification; no executed comparison against the source method exists (`research/validation-protocol.md:12`). |
| R15 | Reasoning `Tier` planner metadata and token-economy rules: `SKILL.md` ("Tier is planner metadata, not a routing guarantee"), `references/token-economy.md` | Provider ladder (`EULEN_PROVIDER_LADDER_ARCHITECTURE.md`) | (b) Source states the tier selects no model and claims no savings; `references/token-economy.md` final section states "those numbers are not reproducible here". |
| R16 | Research basis citations: `README.md:204-232` | `doc/` research set | (b) Citations motivate failure modes only (`README.md:210`); URLs were not fetched (unverified, see ledger). No unit of code or data attaches to our project. |
| R17 | Gate templates: `templates/gates-leaf.md`, `gates-node.md`, `PLAN.md` | None | (a) Templates for the source grammar (R2); no consumer. |
| R18 | Source CI matrix: `.github/workflows/test.yml` | `.github/workflows/ci.yml` | (a) Runs the source's Node tests on Node 16/20/24 and Windows/macOS/Linux; our CI is Python 3.13 on a Linux amd64 runner profile (`ci.yml` header comment) with no Node step. |

## 3. Coverage ledger

Classification codes: A = adopt-as-is candidate, I = idea-only candidate, N = no target in our project, D = documentation only, T = test code, C = config/metadata.
Methods: `R` read in full; `X` executed; `G` grep/structure enumeration; `S` spot-validated.

### 3.1 Source units

| Unit | Class | Method | Result |
|---|---|---|---|
| `README.md` (244 lines) | D | R | Rejected R1, R16 |
| `SKILL.md` (104) | A/I | R | R1, R14, R15 |
| `CHANGELOG.md` (114) | D | R | Feature inventory; no unit with a target |
| `CONTRIBUTING.md` (66) | D | R | N |
| `SECURITY.md` (72) | D | R | R4, R8 |
| `LICENSE` (21) | C | R | MIT |
| `package.json` (13), `.gitignore` (7), `agents/openai.yaml` (6) | C | R | N |
| `.github/workflows/test.yml` (50) | C | R | R18 |
| `references/gates.md` (149) | D | R | R2, R3 |
| `references/method.md` (49) | D | R | R14 |
| `references/orchestration.md` (107) | D | R | R14 |
| `references/dispatch.md` (82) | D | R | R10 |
| `references/parallel.md` (133) | D | R | R9 |
| `references/token-economy.md` (48) | D | R | R15 |
| `research/validation-protocol.md` (81) | D | R | R1 |
| `templates/PLAN.md` (116), `gates-leaf.md` (51), `gates-node.md` (51) | D | R | R17 |
| `scripts/lib/gates.mjs` (953): `sleep`, `sha256`, `isTransientWindowsFsError`, `pathIsInside`, `sameFileIdentity`, `sameSnapshot`, `assertRegularSingleLink`, `statCurrentNamedFile`, `readStableRegularFile`, `realDirectoryInside`, `namedEntry`, `replaceAtomic`, `parseRegex`, `parseGates`, `formatDocument`, `qualify`, `gateDefinitionDigest`, `automaticEvidencePrefix`, `classifyGateEvidence`, `gateState`, `tail`, `validateScopeId`, `normalizeOwnsGlob`, `literalPrefix`, `globsOverlap`, `scopeRoot`, `listScopes`, `markdownDiscovery`, `scopeDiscovery`, `legacyDiscovery`, `scopeFiles`, `legacyFiles`, `targetFromDiscovery`, `resolveTarget`, `statusLogPath`, `hookStatePath`, `assertSafeStatePath`, `writeAtomic`, `lockDirectory`, `canonicalLockTarget`, `withFileLock`, `appendStatus`, `readLeasesUnlocked`, `readLeases`, `leaseRegistry`, `claimLeases`, `releaseLeases` | I/N | R (all lines), X via tests | R2, R3, R8, R9 |
| `scripts/gate-check.mjs` (960): `terminalSafe`, `parseArgs`, `failUsage`, `asDirectory`, `timeoutValue`, `jobCount`, `readLedgerFile`, `loadLedger`, `executableCandidates`, `resolveShell`, `resolvedGateCwd`, `oracle`, `approvalOracleSignature`, `pathIsInside`, `approvalPath`, `assertPrivateApprovalEntry`, `validatedApprovalDir`, `assertApprovalDirUnchanged`, `readApprovalFile`, `approvalExists`, `recordApproval`, `printOracle`, `acquireRegexWorker`, `releaseRegexWorker`, `safeRegexMatch`, `outputFingerprint`, `runCheck`, `runRolling`, `failureOutput`, `evidenceFor`, `insertOrUpdateEvidence`, `resultKey` | I/N | R (all lines), X (scratch ledger: status, unapproved run, approve+run, definition edit) | R3, R4, R6, R7 |
| `scripts/lib/dispatch.mjs` (293): `record`, `emptyState`, `count`, `fail`, `safeDiagnostic`, `validId`, `validHandle`, `validReason`, `validTime`, `hasOwn`, `validateState`, `readState`, `dispatchStatePath`, `getDispatchWave`, `dispatchIssues`, `dispatchStatus`, `updateDispatch` | N | R, X via `tests/dispatch-tests.mjs` | R10 |
| `scripts/dispatch-check.mjs` (139): `usage`, `terminalSafe`, `die`, `summary`, CLI body | N | R | R10, R7 |
| `scripts/stop-hook.mjs` (211): `safeHostText`, `normalizeHookState`, `readHookState`, `allow`, `clearSessionState`, `handoffMessage`, body | I | R | R11 |
| `scripts/install-hooks.mjs` (205): `usage`, `isObject`, `validateSettings`, `quote`, `isOurHandler`, `nextSettings`, `persist`, body | N | R | R13 |
| `scripts/gate-lint.mjs` (245): `terminalSafe`, `add`, body | N | R, X (scratch ledger) | R5, R7 |
| `scripts/lib/process-tree.mjs` (161): `windowsTaskkillPath`, `syncFailure`, `childExited`, `terminateProcessTree` | N | R | R12 |
| `scripts/lib/check-supervisor.mjs` (46) | N | R | R12 |
| `scripts/lib/regex-worker.mjs` (9) | I | R | R6 |
| `tests/run-tests.mjs` (659) | T | X: 34 of 34 passed (9 s); titles enumerated by `G`; bodies not read | N |
| `tests/dispatch-tests.mjs` (707) | T | X: 27 of 27 passed (9 s); titles enumerated; bodies not read | N |
| `tests/hardening-tests.mjs` (1423) | T | X: 51 of 51 passed (25 s); titles enumerated; bodies not read | N |
| `tests/stress-tests.mjs` (715) | T | X: 24 of 24 passed (20 s); titles enumerated; bodies not read | N |
| `tests/lint-tests.mjs` (398) | T | X: 29 of 29 passed (3 s); titles enumerated; bodies not read | N |
| `tests/contract-tests.mjs` (127) | T | X: 8 of 8 passed; titles enumerated; bodies not read | N |
| `tests/self-check.mjs` (366) | T | X: "self-check ok (15/15)"; bodies not read | N |
| Generated data in the source | n/a | G: `git ls-files` (37 files) lists no generated data file | none exists |

Executed results for the source (L-exec): `node` v22.22.0, `UNLAZY_APPROVAL_DIR` set outside the repository; `gate-lint.mjs` on a two-gate scratch ledger: three warnings (`tautological-check`, `manual-gate`, `unmeasured-number`), "LINT OK (3 warning(s))", exit 0; `gate-check.mjs --status`: exit 1 and no execution; unapproved normal run printed "APPROVAL REQUIRED ... NOT RUN"; `--approve` ran the gate and wrote evidence beginning `automatic-evidence=v1; definition-sha256=`; editing the `CHECK:` text then yielded "checked but automatic evidence is stale or unbound".

### 3.2 Units of our project examined

| Unit | Method | Used for |
|---|---|---|
| `CLAUDE.md` (§1, §4, §8.2, §8.8, §8.9) | R | R1, R14 |
| `AGENTS.md` (first 80 lines), `EULEN_BACKEND_ARCHITECTURE.md` (tag definitions, lines 12-35; keyword greps) | R/G | `[DECIDED]`/`[OPEN]` screen |
| `EULEN_REPO_RESEARCH_SYNTHESIS.md` (verdict matrix format, evidence tags) | R | Prior-research conventions |
| `MERGE_RECONCILIATION.md` | R (first 60 lines) | R2 |
| `.gitignore`, `.pre-commit-config.yaml`, `pyproject.toml` (first 80 lines, declared runtime), `.python-version` | R | R1, R13, environment |
| `.github/workflows/ci.yml` (header, input block), all workflows (grep for `node-version`, `setup-node`, `npm`) | R/G | R1, R18 |
| `tools/evidence.py` (lines 1-150) | R | R3, R8 |
| `tools/capacity_sim/run.py` (lines 176-215 and grep) | R/G | R4, R12 |
| `eulen/observability/logging.py` (lines 1-200) | R, X (probe) | R7 |
| `eulen/agent/toolloop.py` (docstring and signatures), `eulen/agent/stopcondition.py` (lines 1-200), `eulen/agent/deep_research.py` (grep of verification lines 605-608) | R/G | R11 |
| `eulen/data/scheduling.py` (lines 10-17) | R | R9 |
| `tests/eulen/analytics/test_activity.py` (lines 75-110), `tests/eulen/knowledge/test_evaluation.py` (lines 100-135) | R | R2 |
| `eulen/`, `tools/`, `config/`, `economics/` `*.py` | X: AST scan of `re.*` calls (89 calls, 7 non-literal first arguments) | R6 |
| Remaining `eulen/**`, `tools/**`, `tests/**`, `eval/**`, `doc/**` | G only (file listing, keyword greps); contents not read | Not examined beyond listing |

### 3.3 Unverified

- Source behavior on Windows, macOS, and Node 16/20/24 (its CI matrix, `test.yml`) was not run; only Node v22.22.0 on Linux.
- Bodies of the seven source test files were not read line by line.
- The external URLs in `README.md:204-232` (arXiv, METR, inkeep, aider) were not fetched.
- Source repository history beyond the 50 commits cloned, and its GitHub issues and pull requests, were not inspected.
- `git rev-list --count HEAD` reports 49 in the shallow clone; the full commit count is unverified.
- Whether `AIMWARE_CONCEPT.md` `[DECIDED]` items beyond those restated in `EULEN_BACKEND_ARCHITECTURE.md` bear on any row is unverified, because that file is absent.
- Remaining files of our project not listed in 3.2 were not read.
