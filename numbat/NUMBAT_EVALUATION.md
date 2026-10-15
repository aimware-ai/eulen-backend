# Numbat evaluation

- Source: https://github.com/perplexityai/numbat, commit `cea76869b6cc55c2f05ba8f267db9653b9aa7972` (committed 2026-10-14T22:35:06+01:00), 466 tracked files, licence Apache-2.0 (`LICENSE`), Go 1.26.9 (`go.mod`).
- What the source is: a single-binary Go endpoint monitor for local coding agents; inputs are hook payloads, OTLP/HTTP logs and on-disk agent session files; detections are CEL rules over a normalised event model; output is NDJSON records; optional enforce mode; case bundles with SHA-256 manifests. It is a command-line program, not a library.
- Evaluated against: `aimware-ai/eulen-backend` at `origin/main` `6e97525fdd88f49730d69082d7fad23a363eec60` (fetched immediately before the worktree was created; unchanged at commit time).
- Declared runtime used for runs: Python `>=3.13,<3.14` (`pyproject.toml:5`), uv `0.11.21` (`.github/workflows/ci.yml:118`), httpx2 2.12.0 (`uv.lock:1525-1526`), fastapi 0.141.1, starlette 1.6.0 (`uv.lock:3974-3975`), uvicorn 0.52.4 (`uv.lock:4541-4542`). Python runs used 3.13.16.
- Run date: 2026-10-15.
- [DECIDED]/[OPEN] registry consulted: `EULEN_BACKEND_ARCHITECTURE.md` (`AIMWARE_CONCEPT.md` is not in the repository). No [DECIDED] or [OPEN] item was found that F1-F4 would contradict or close: searches of `EULEN_BACKEND_ARCHITECTURE.md`, `OPERATIONS.md`, `EULEN_BACKEND_IMPLEMENTATION_PLAN.md` and `AGENTS.md` for dependency-audit, update-bot, supply-chain, property-test, fuzz, action-pinning and request-body-size terms returned no governing text (§21.7, `EULEN_BACKEND_ARCHITECTURE.md:2116`, names TLS, CORS, security headers, output encoding, parameterised queries and Sentry scrubbing only).

---

## 1. Findings

### F1. Dependency-vulnerability audit job and automated dependency-update PRs

- What is useful, and where in the source:
  - A CI job that installs a vulnerability scanner at a pinned version and runs it over the whole dependency graph, failing the job on a finding: `.github/workflows/ci.yml:165-183` (job `govulncheck`: `govulncheck@v1.6.0`, `govulncheck ./...`, 10-minute timeout).
  - Weekly, grouped update PRs for the language ecosystem and for GitHub Actions: `.github/dependabot.yml:1-20`.
  - URLs: https://github.com/perplexityai/numbat/blob/cea76869b6cc55c2f05ba8f267db9653b9aa7972/.github/workflows/ci.yml#L165-L183 and https://github.com/perplexityai/numbat/blob/cea76869b6cc55c2f05ba8f267db9653b9aa7972/.github/dependabot.yml#L1-L20
- Why: `uv.lock` pins 298 packages (X6); no step in `.github/workflows/*.yml`, no `.pre-commit-config.yaml` entry and no `pyproject.toml` entry runs a vulnerability audit, and `.github/` contains no `dependabot.yml` or Renovate configuration (directory listing: `actions/`, `workflows/`).
- How: export the locked set (`uv export --frozen --all-groups --no-hashes --no-emit-project`), audit it against a vulnerability database in CI, fail on findings; add an update-bot configuration for the `pip`/`uv` and `github-actions` ecosystems.
- Proof (executed 2026-10-15, X6): `pip-audit 2.10.1` over the exported 298-package lock set (`--no-deps --disable-pip`) exited 1 with "Found 61 known vulnerabilities in 14 packages". `uv audit` exists in uv 0.11.21 (`uv audit --help`); its live run failed in the sandbox because `https://api.osv.dev/v1/querybatch` was unreachable (X7), so its findings output is unverified.
- References: numbat sources above; https://pypi.org/project/pip-audit/ (2.10.1); `uv audit --help`.
- Exact target point in our project:
  - `.github/workflows/ci.yml`: `jobs:` block at line 120; existing jobs `lint` (121), `type-check` (144), `test` (162), `calibrate` (361), `memory-eval` (450), `judge-validation` (534), `evidence` (617), `build` (694); `UV_VERSION` at line 118.
  - `.github/dependabot.yml`: file does not exist.
- Adoption type: package used as-is — `pip-audit` 2.10.1 (PyPI classifier "Apache Software License") or `uv audit` (uv 0.11.21, licence expression `MIT OR Apache-2.0`, read from the installed wheel metadata); the update-bot is a GitHub-hosted feature with no licence artifact. The CI job and the update-bot configuration are written natively; numbat contributes the idea only.

### F2. Bounded property/fuzz tests of untrusted-input parsers, run as a CI gate

- What is useful, and where in the source:
  - A dedicated `fuzz` CI job that runs each fuzz target for a fixed 30 s budget, so the job's duration is bounded: `.github/workflows/ci.yml:90-128` (extract parsers 106-113, redaction decoder 115-119, shell analysis 121-122, OTLP decoder 124-125, record limit 127-128).
  - Targets assert invariants rather than examples: `internal/redact/redact_test.go:1425` (`FuzzString`), `internal/redact/json_test.go:45` (output stays valid JSON), `internal/redact/tool_input_test.go:73` (output stays valid UTF-8 and within 200 runes), `internal/extract/fuzz_test.go:39-67` (no panic across 10 parsers), `internal/output/record_limit_test.go:226`, `internal/otel/fuzz_test.go:5`, `internal/rule/shell_test.go:1448` (deterministic and bounded output), `internal/extract/codex_code_mode_test.go:481`.
  - URL: https://github.com/perplexityai/numbat/blob/cea76869b6cc55c2f05ba8f267db9653b9aa7972/.github/workflows/ci.yml#L90-L128
- Why: our tests of `eulen/knowledge/external/guard.py` are example-based (`tests/eulen/knowledge/external/test_guard.py`); no property-based testing library is declared (`hypothesis` is absent from `pyproject.toml` and `uv.lock`); no test in `tests/` imports one.
- How: express the module's documented contract as a property (for the guard: only the module's own rejection exception, or a pinned result, for any generated URL) and run it with a bounded example budget in CI.
- Proof (executed 2026-10-15, X9): a `hypothesis 6.169.4` property over `guard.resolve_and_pin` with a fixed resolver, 60,000 generated URLs built from URL-significant fragments: the first counterexample to the module's exception contract appeared after 22 examples; totals were 51,830 rejected through the module's own exception, 102 accepted, 8,068 raised an exception type outside the contract; among the 102 accepted, 0 host disagreements with httpx2's parser. The counterexample inputs and their consequences are reported to the requester outside this file.
- References: numbat sources above; https://hypothesis.readthedocs.io/.
- Exact target point in our project: `tests/eulen/knowledge/external/test_guard.py` (new property cases alongside the existing module); `eulen/knowledge/external/guard.py` — `urlsplit` call at line 376, `admissible_url` at 416, `resolve_and_pin` at 427, `resolve_and_pin_async` at 470, second `urlsplit` at 492; `pyproject.toml` `dev` dependency group (line 367); `.github/workflows/ci.yml` (`test` job at line 162 or a new job).
- Adoption type: package, dev group only — `hypothesis` 6.169.4, licence expression `MPL-2.0` (installed metadata); the bounded CI gate is written natively; numbat contributes the idea only.

### F3. GitHub Actions hardening: full-SHA pins, least-privilege `permissions`, `persist-credentials: false`

- What is useful, and where in the source:
  - Top-level `permissions: contents: read`: `.github/workflows/ci.yml:8-9`; `.github/workflows/release.yml:14`.
  - Every `uses:` pinned to a full 40-hex commit SHA with a trailing version comment, and every checkout with `persist-credentials: false`: `.github/workflows/ci.yml:27-29` and the same pair repeated per job (71-73, 95-97, 135-137, 170-172); `.github/workflows/release.yml:25-29, 59, 80`.
  - The `github-actions` ecosystem in the update-bot configuration keeps the pins current: `.github/dependabot.yml:12-20`.
  - URL: https://github.com/perplexityai/numbat/blob/cea76869b6cc55c2f05ba8f267db9653b9aa7972/.github/workflows/ci.yml#L8-L29
- Why: counts in our `.github/` (X8, grep): `uses:` entries are `actions/checkout@v5` ×18, `astral-sh/setup-uv@v7` ×15, `actions/upload-artifact@v6` ×1 (all mutable tags) and the local action ×16; 0 of 7 workflows declare a top-level `permissions:`; 0 occurrences of `persist-credentials`.
- How: pin each action to a commit SHA; declare read-only default permissions and widen per job; disable credential persistence on checkout; verify with a workflow auditor.
- Proof (executed 2026-10-15, X8): `zizmor 1.31.0 --offline` on our `.github/` reports 96 findings — `unpinned-uses` 34, `artipacked` 18, `excessive-permissions` 17, `self-repository` 16, `template-injection` 11; severity High 41, Medium 39, Low 16. The same tool on numbat's `.github/` reports 3 findings (1 High, 2 Medium; 4 further findings suppressed by its own annotations).
- References: numbat sources above; https://github.com/zizmorcore/zizmor (1.31.0).
- Exact target point in our project: `.github/workflows/capacity-sim.yml`, `ci.yml`, `identity-bakeoff.yml`, `identity-deployed.yml`, `r2-artifact-check.yml`, `refresh-diag.yml`, `rotation-proof.yml`; `.github/actions/r2-artifact/action.yml` (the 7 `template-injection` findings at line 62; `capacity-sim.yml` lines 133 and 152 hold the other 4).
- Adoption type: package as-is for verification — `zizmor` 1.31.0, licence `MIT` (installed metadata); SHA pins, `permissions` blocks and `persist-credentials` settings are written natively in the workflows; numbat contributes the idea only.

### F4. Hard byte limit on request bodies read by pre-authentication handlers

- What is useful, and where in the source:
  - A fixed cap applied before any decoding, with overflow answered 413 rather than truncating: `cmd/numbat/collect.go:45-47` (`maxOTLPBody` = 4 MiB) and `:486-517` (`readOTLPBody`: wire body capped, gzip bodies capped again after decompression, 413 on either overflow); stdin payloads capped the same way: `cmd/numbat/hook.go:589, 622-649`.
  - Tests pin the behaviour at the boundary: `cmd/numbat/collect_test.go:760-771` (decompressed gzip over cap → 413), `:892-909` (oversize body → 413, never a truncated parse), `cmd/numbat/hook_oversize_test.go:90-123` (cap−1, cap and cap+1 bytes).
  - URLs: https://github.com/perplexityai/numbat/blob/cea76869b6cc55c2f05ba8f267db9653b9aa7972/cmd/numbat/collect.go#L486-L517 and https://github.com/perplexityai/numbat/blob/cea76869b6cc55c2f05ba8f267db9653b9aa7972/cmd/numbat/collect_test.go#L892-L909
- Why: three handlers read the whole body into memory with `await request.body()`: the unauthenticated Stripe webhook before signature verification (`eulen/billing/router.py:341`), the signed administrative request reader (`eulen/billing/admin.py:173`), and the analytics body reader (`eulen/analytics/router.py:85`). No size limit is configured in `eulen/main.py` (`add_middleware` calls at lines 389-390 are `CorrelationIdMiddleware` and `SecurityHeadersMiddleware`; CORS at 391), `Procfile` runs `uvicorn eulen.main:create_app --factory` with no body option, and `uvicorn --help` (0.52.4) lists no request-body limit. No route uses `UploadFile` or `File(` (grep over `eulen/`). `OPERATIONS.md:743` lists Railway limits (15-minute request, 5-minute idle, connection and request-rate ceilings) and states no request-body limit.
- How: apply a byte limit at the ASGI layer before the endpoint reads the stream; answer 413.
- Proof (executed 2026-10-15):
  - X10a, real `billing.router` + real `StripeGateway`, ASGI harness, unsigned body: 1/16/64/256 MiB → HTTP 400 at every size, every byte consumed, peak traced memory 4.4/64.4/256.4/1024.4 MiB.
  - X10b, same harness with Starlette's `RequestBodyLimitMiddleware(max_body_size=1 MiB)` added via `app.add_middleware`: 256 MiB body → HTTP 413, 0 bytes consumed, peak 0.2 MiB; 1 MiB body (equal to the cap) → unchanged (HTTP 400, 1,048,576 bytes consumed, peak 4.4 MiB).
  - X10c, same harness with `app.max_body_size = 1 MiB` set on the FastAPI instance: no effect (256 MiB consumed, peak 1024.4 MiB). Cause: `fastapi/applications.py:1020` overrides `build_middleware_stack`, while the `max_body_size` handling sits in `starlette/applications.py:75-76`.
  - X10d, real `create_app()` (no lifespan), `POST /v1/threads` with a 256 MiB declared body and no token: the route's dependency (accounts-runtime lookup) is resolved before the body is read; it raised `RuntimeError` after 0 of 268,435,468 bytes were consumed (peak 0.8 MiB). The same run at 1 MiB: 0 of 1,048,588 bytes consumed, peak 0.7 MiB.
- References: numbat sources above; installed `starlette/middleware/body_limit.py` (starlette 1.6.0, licence expression `BSD-3-Clause`).
- Exact target point in our project: `eulen/main.py:389-391` (middleware registration, order note at lines 384-388); `eulen/billing/router.py:341`; `eulen/billing/admin.py:173`; `eulen/analytics/router.py:85`.
- Adoption type: package capability already in the lock file — `starlette.middleware.body_limit.RequestBodyLimitMiddleware` from starlette 1.6.0, used as-is through `add_middleware`; no new dependency; numbat contributes the idea only.

---

## 2. Rejected

Each entry: what was dropped, its source in numbat, proof of rejection (file:line or executed run), and any conflict with a [DECIDED] or [OPEN] item.

- R1. Scrubbing percent-encoded forms of configured secrets from log/exception text. Source: `internal/redact/redact.go` (normalised percent-decode view), `internal/redact/redact_test.go`. Proof: X11 — `Redactor.text()` (`eulen/observability/redaction.py:157-165`) leaves the URL-encoded form of a configured secret inside an `httpx2.HTTPStatusError` message in isolation; X11b — through `providers.get_json` (`eulen/knowledge/external/providers/__init__.py:220-256`; transport failures are raised with the exception type name only at line 249; status failures are built from the status code only at 151, 166 and 217) the raised `ProviderError` carries no URL, and neither the raw nor the encoded secret appears in the message or the `__cause__` chain for a transport failure and for an HTTP 401. No reachable path; no measurable gain.
- R2. Running the numbat binary as-is on this project's own agent sessions. Source: whole program. Proof: X1 build exit 0; X5 scan of this session's transcript — 0.444 s, 1 artifact scanned, 0 events emitted, 0 findings, 5 indicators, 10 diagnostics (itemised: 5× "dynamic command executable", 3× "unhandled entry type"); `.gitignore:6` ignores `.claude/`, so a hook configuration for the agent cannot be committed to this repository. No finding on project activity was produced.
- R3. Case-bundle manifest with per-file SHA-256 and a verify command, for the account export. Source: `internal/casebundle/build.go`, `verify.go`, `cmd/numbat/case.go` and tests. Proof: `eulen/analytics/account_export.py:93, 133-152, 363-373` writes a manifest of subject id, deletion flag, assembly time, per-table row counts and object-storage keys; the module contains no digest computation (grep `sha256|digest|hashlib` → 0 matches); the archive is internal, audited before execution and deleted after 7 days (`EULEN_BACKEND_ARCHITECTURE.md:2322`; [DECIDED] row 82, founder 2026-08-21, `EULEN_BACKEND_ARCHITECTURE.md:2623`: "Platform-side only, internal … no user-facing archive"). No consumer that would verify per-member digests was demonstrated.
- R4. Retry buffering / durable delivery for an NDJSON HTTP sink (also: file-append sink, fan-out sink). Source: `internal/output/httpsink.go`, `filesink*.go`, `multisink.go`, `cmd/numbat/sink.go` and tests. Conflict: [DECIDED] founder 2026-09-27, `EULEN_BACKEND_ARCHITECTURE.md:2280` — the analytical copy in Tinybird is "allowed to fail without failing the work"; `eulen/analytics/tinybird.py` module text: ingestion failures "are logged and swallowed", the nightly reconciliation (`eulen.analytics.reconciliation`) notices gaps. The product has no file-output sink.
- R5. Shell / PowerShell / cmd static analysis, the CEL rule engine, precompiled checked expressions, sequence correlation, taint-based fail-open enforcement, and the 51 detection rules. Source: `internal/rule/*`, `internal/pipeline/*`, `internal/sequence/*`, `internal/finding/*`, `internal/state/*`, `internal/applypatch/*`, `rules/**`. Proof: no subprocess or shell execution in `eulen/` (grep for `subprocess|os.system|shell=True|create_subprocess` → 0 matches); no CEL library in `pyproject.toml`; correlation in the product is SQL over device signal and ASN (`eulen/security/abuse.py` module text; `EULEN_BACKEND_ARCHITECTURE.md:398`, §6.3). X4: `go generate ./rules` regenerated 51 checked expressions with no change to the 51 committed `.pb` files; X3 benchmarks recorded for reference.
- R6. OTLP/HTTP log decoder, receiver and event-name aliasing. Source: `internal/otel/*`, `cmd/numbat/collect.go` (decoder part). Proof: grep for `otlp|opentelemetry|protobuf` over `eulen/`, `config/`, `pyproject.toml` → 0 matches; the product exposes no OTLP endpoint.
- R7. Indicator extraction (URL, domain, IP, hash, email; defang/refang). Source: `internal/output/indicators.go`, `indicators_extract.go`, `indicators_test.go`. Proof: no threat-indicator surface in `eulen/` (grep `indicator of compromise|\bioc\b` → no source-code match).
- R8. Coding-agent transcript extractors, artifact discovery, hook payload resolvers, per-agent config installers, and the normalised endpoint event model. Source: `internal/extract/*`, `internal/discover/*`, `internal/hook/*`, `internal/model/*`. Proof: `eulen/` reads no coding-agent session store and edits no agent configuration (grep for `.claude/|.codex|.cursor|.gemini|.windsurf` → only unrelated `follower.cursor` matches in `eulen/chat/streaming.py:506-533`).
- R9. Bounded zstd decoder (memory and window limits). Source: `internal/discover/open.go:12, 46-51`. Proof: grep `zstd|zstandard` over `eulen/` and `pyproject.toml` → 0 matches; archive inputs are bounded in `eulen/knowledge/ingestion/hardening.py:81-85` (`ARCHIVE_MAXIMUM_MEMBERS` 10,000; `ARCHIVE_MAXIMUM_UNCOMPRESSED_BYTES` 1 GiB; `ARCHIVE_MAXIMUM_MEMBER_BYTES` 512 MiB; ratio guard 1,000 above a 10 MiB floor).
- R10. Import-boundary, dependency-allowlist and licence-coverage tests. Source: `internal/archguard/archguard_test.go`, `THIRD_PARTY_LICENSES.txt`, `go.mod`/`go.sum`. Proof: `tests/eulen/test_package_layout.py` already enforces module layout (`EULEN` iteration at lines 52-58, `config` checks at 89-94, per-package source walk at 135); a dependency/licence allowlist test is absent (grep `pip-licenses|licen[cs]e_allow|License-Expression` over `tests/` → 0 matches); no executed run in this evaluation showed a violation it would catch, so no measurable gain was demonstrated.
- R11. Key-name obfuscation resistance and additional token shapes in redaction (AWS, GitHub, Slack, OpenAI key shapes; PEM headers). Source: `internal/redact/redact.go`, `redact_test.go`. Proof: our secrets are known by identity and substring-scrubbed (`eulen/observability/redaction.py:148-165` `Redactor.__init__`/`text`; configured values of at least 8 characters, `_MIN_SECRET_LENGTH` at line 48), with shape patterns for bearer/basic, JWT, Stripe and connection-string userinfo (`redaction.py:112-121`); the collected secret set comes from settings (`eulen/observability/logging.py` `collect_secret_values`). No path was found where an attacker controls a credential key spelling.
- R12. Published JSON-schema ↔ struct drift test. Source: `internal/output/schema_docs_test.go`, `internal/model/celview_drift_test.go`, `docs/schema/**`. Proof: no hand-maintained schema files in our repository (`git ls-files` filter for `openapi|schema.*\.json$` → none); the OpenAPI document is generated by FastAPI (`eulen/main.py:381`, `openapi_url="/openapi.json"`).
- R13. Counting JSON ASCII-escape inflation against the record cap. Source: `internal/output/tool_content_test.go`. Proof: Arabic-carrying serialisers already use `ensure_ascii=False` (`eulen/chat/streaming.py:239, 315, 378, 419`; `eulen/observability/logging.py:149`; `eulen/analytics/sender.py:233`); the default-escaping serialisers (`eulen/analytics/tinybird.py:634`, `eulen/analytics/streams.py:99`) carry identifiers, enumerations and numbers only (row builders at `eulen/analytics/tinybird.py:347` and `eulen/analytics/streams.py:156, 186, 218`).
- R14. Durable checkpointed tailing, rotation detection and re-delivery signalling for a shipped NDJSON file. Source: `cmd/numbat/ship.go`, `ship_input.go`, `ship_platform_*.go` and tests. Conflict: [DECIDED] 2026-09-27 (R4); the product ships no log file to a collector.
- R15. Control-character escaping of untrusted text in terminal output. Source: `cmd/numbat/timeline.go:322`. Proof: the product has no terminal-rendering surface (R19).
- R16. Redacting credential keys inside JSON that is serialised inside a string value. Source: `internal/redact/json.go`, `serialized_content_test.go`. Proof: `Redactor.value` on a string applies text patterns only (`eulen/observability/redaction.py:173-186`); the only places `eulen/` echoes a response body into an error are `eulen/inference/visual_embedding.py:241, 249, 253` (provider response truncated to 200 characters, provider-side content); grep for `response.text|json.dumps(` over `eulen/` found no path that logs a JSON string holding a user-controlled credential key.
- R17. Test that every outbound hook/client carries an explicit timeout. Source: `internal/hook/install_timeout_test.go:12-74`. Proof: X12 — `httpx2.AsyncClient().timeout` is `Timeout(timeout=5.0)` in httpx2 2.12.0; constructors without `timeout=` (`eulen/main.py:149`, `eulen/worker.py:678`, `eulen/workspace/reference_manager_router.py:100, 140, 209`, `eulen/knowledge/reembed.py:161`, `eulen/knowledge/ingest.py:171`) inherit it; others pass it explicitly (`eulen/inference/visual_embedding.py:162`, `eulen/knowledge/rerank.py:162`).
- R18. Bounded gzip request-body decompression. Source: `cmd/numbat/collect.go:496-513`, `collect_test.go:723-771`. Proof: grep `GZipMiddleware|Content-Encoding|content_encoding` over `eulen/` → 0 matches; the service decompresses no request bodies.
- R19. The numbat command-line surface (subcommands, help, flag validation, `timeline`, `agents`, `rules`, `case`, `version`). Source: `cmd/numbat/*`, `internal/version/*`. Proof: the product surface is the HTTP API (`eulen/main.py`); `Procfile` entries are process roles only.
- R20. Release packaging (GoReleaser, release workflow, signed binaries). Source: `.goreleaser.yaml`, `.github/workflows/release.yml` (pinning/permissions part is F3). Proof: deployment is Railway via `railway.json`, `nixpacks.toml` and `Procfile`; `.github/workflows/` contains no release workflow (files listed in F3).

---

## 3. Coverage ledger

### 3.1 Legend

- Status `read`: every line read.
- Status `read as diff against v0.5.0 plus per-version README`: `docs/schema/v0.2.0`, `v0.3.0`, `v0.4.0` JSON schemas compared with `v0.5.0` (read in full), plus their READMEs.
- Status `inventory only (test names via grep); not line-read`: unverified at line level; the module under test was read in full and is classified from its source; test function names were enumerated. 60 test files carry this status in whole or in part; they total 33,316 unread lines (codex extractor test: lines 901-1744 only).
- Status `not byte-read; regenerated …`: 51 generated protobuf files under `rules/internal/checked/`; verified by regeneration (X4), not by reading bytes.
- Classification codes: `F#` = finding in §1; `R#` = rejection in §2; "reviewed; no item beyond F1-F4 and R1-R20" = read, nothing further extracted.
- Source-code totals: 466 tracked files; 120,313 text lines; 329 files fully read plus 24 schema files read as diffs, 2 files read at header/component level, 51 binary files regenerated, 60 files with an unread test-line component.

### 3.2 Executed runs

- X1. `go build ./cmd/numbat` (go1.26.9 linux/amd64): exit 0; binary 25,920,164 bytes.
- X2. `go test ./...` in the numbat clone: exit 0; 18 packages ok (cmd/numbat 33.164 s, internal/hook 5.808 s, internal/redact 5.061 s, rules 3.436 s).
- X3. Benchmarks, `go test -bench . -benchtime 200ms` on Intel Xeon 2.80 GHz, 4 CPUs (`rules`, `internal/rule`, `internal/output`): `BuiltinEngineCommandEval` tool_result 23,866 ns/op, file_read 27,884, short_command 139,367, 64_segments 5,712,567, long_docker_argv 4,215,308; `BuiltinEngineCompile` 307,871,515 ns/op (112.8 MB, 1,036,600 allocs); `BuiltinSourceLoad` 11,058,135; `BuiltinCheckedExpressionLoad` 1,057,238; `BuiltinEngineChecked` 118,547,429 ns/op (44.0 MB, 710,700 allocs); `RuleEnvironment` 142,908; `AnalyzeShellCommands` 64 B 9,140 ns/op, 12,288 B 170,141, 262,144 B 4,119,990; `EmitRecordLimit` disabled 13,618,583, fitting 13,810,598, omitted 13,374,805 ns/op.
- X4. `go generate ./rules`: "generated 51 checked expressions"; no change to any committed `.pb`. `numbat rules check` is exercised by `cmd/numbat/main_test.go:334-344` ("rules ok: 51 compiled"), which passed in X2.
- X5. `numbat scan --agent claude --emit findings --emit indicators` over this session's transcript: 0.444 s; artifacts_scanned 1; events_emitted 0; findings_emitted 0; indicators_emitted 5; diagnostics 10.
- X6. `uv export --frozen --all-groups --no-hashes --no-emit-project` → 298 pinned packages; `uvx pip-audit` 2.10.1 `-r … --no-deps --disable-pip` → exit 1, "Found 61 known vulnerabilities in 14 packages" (accelerate, diskcache, docling, docling-slim, langchain, langgraph-sdk, multidict, oauthlib, pyjwt, pypdf, ragas, urllib3, virtualenv, weasyprint).
- X7. `uv audit --output-format json`: exit non-zero; "Request failed after 3 retries … https://api.osv.dev/v1/querybatch … client error (Connect)".
- X8. `zizmor 1.31.0 --offline` on our `.github/`: 96 reported findings (per-audit and severity counts in F3); on numbat's `.github/`: 7 findings of which 4 suppressed, 3 reported. `uses:` and `permissions:` counts in F3 from grep over `.github/`.
- X9. Property run of `guard.resolve_and_pin` (`hypothesis 6.169.4`, 60,000 examples, fixed resolver returning one public address); counts in F2.
- X10. Request-body harness (ASGI, tracemalloc): a: `billing.router` baseline; b: with `RequestBodyLimitMiddleware`; c: with `app.max_body_size`; d: `create_app()` + `POST /v1/threads`; results in F4.
- X11. `Redactor.text()` against an `httpx2.HTTPStatusError` whose message holds a URL-encoded configured secret (secret leaks in isolation); X11b: the same secret through `providers.get_json` — absent from message and `__cause__` chain.
- X12. `httpx2.AsyncClient().timeout` → `Timeout(timeout=5.0)` (httpx2 2.12.0).
- X13. Licence metadata read from installed distributions: hypothesis 6.169.4 `License-Expression: MPL-2.0`; pip-audit 2.10.1 classifier "Apache Software License"; zizmor 1.31.0 `License: MIT`; uv 0.11.21 `MIT OR Apache-2.0`; starlette 1.6.0, uvicorn 0.52.4 `BSD-3-Clause`; fastapi 0.141.1 `MIT`.

### 3.3 Unverified items

- `uv audit` findings output (X7: database unreachable from the sandbox).
- Railway edge request-body limit (not stated in `OPERATIONS.md:743`; not measured).
- Behaviour of F4's middleware under the deployed `uvicorn` process (X10 used an in-process ASGI harness).
- Dependabot behaviour on this repository (hosted GitHub feature; not run).
- numbat behaviour on macOS and Windows (only linux/amd64 executed).
- 60 numbat test files at line level (see §3.1) and the licence texts in `THIRD_PARTY_LICENSES.txt`.
- End-to-end HTTP behaviour of F2's counterexamples through a running API process, and X10d with a valid token (no database available in the sandbox).

### 3.4 numbat units (every tracked file)

| Unit | Lines | Status | Classification |
|---|---:|---|---|
| `.gitattributes` | 2 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `.github/dependabot.yml` | 20 | read | F1, F3 |
| `.github/workflows/ci.yml` | 183 | read | F1, F2, F3 |
| `.github/workflows/release.yml` | 86 | read | F3, R20 |
| `.gitignore` | 7 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `.golangci.yml` | 51 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `.goreleaser.yaml` | 52 | read | R20 |
| `CONTRIBUTING.md` | 109 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `LICENSE` | 201 | header read; standard text not compared | reviewed; no item beyond F1-F4 and R1-R20 |
| `README.md` | 307 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `SECURITY.md` | 81 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `THIRD_PARTY_LICENSES.txt` | 1052 | component headers read; licence body texts not line-read | R10 |
| `cmd/numbat/agents.go` | 780 | read | R19 |
| `cmd/numbat/agents_test.go` | 915 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/case.go` | 180 | read | R3 |
| `cmd/numbat/case_test.go` | 123 | read | R3 |
| `cmd/numbat/collect.go` | 553 | read | F4, R6 |
| `cmd/numbat/collect_sequence_test.go` | 113 | read | R6 |
| `cmd/numbat/collect_test.go` | 1038 | read | F4, R6 |
| `cmd/numbat/content.go` | 95 | read | R19 |
| `cmd/numbat/content_scope_test.go` | 161 | read | R19 |
| `cmd/numbat/history_cli_test.go` | 67 | read | R19 |
| `cmd/numbat/hook.go` | 722 | read | F4, R19 |
| `cmd/numbat/hook_enforce_test.go` | 1683 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/hook_install.go` | 682 | read | R19 |
| `cmd/numbat/hook_oversize_test.go` | 171 | read | F4, R19 |
| `cmd/numbat/hook_test.go` | 1684 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/main.go` | 223 | read | R19 |
| `cmd/numbat/main_test.go` | 525 | read | R19 |
| `cmd/numbat/record_limit_test.go` | 232 | read | R19 |
| `cmd/numbat/redact_emit_test.go` | 181 | read | R19 |
| `cmd/numbat/rules.go` | 457 | read | R19 |
| `cmd/numbat/rules_companion.go` | 311 | read | R19 |
| `cmd/numbat/rules_dir_test.go` | 623 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/run_id.go` | 22 | read | R19 |
| `cmd/numbat/run_id_test.go` | 20 | read | R19 |
| `cmd/numbat/scan.go` | 553 | read | R19 |
| `cmd/numbat/scan_agents.go` | 48 | read | R19 |
| `cmd/numbat/scan_emit_test.go` | 591 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/scan_output_test.go` | 300 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/scan_test.go` | 819 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/sequence_cli_test.go` | 378 | inventory only (test names via grep); not line-read | R19 |
| `cmd/numbat/ship.go` | 829 | read | R14 |
| `cmd/numbat/ship_input.go` | 207 | read | R14 |
| `cmd/numbat/ship_platform_other.go` | 35 | read | R14 |
| `cmd/numbat/ship_platform_unix.go` | 60 | read | R14 |
| `cmd/numbat/ship_platform_windows.go` | 53 | read | R14 |
| `cmd/numbat/ship_recovery_test.go` | 398 | inventory only (test names via grep); not line-read | R14 |
| `cmd/numbat/ship_test.go` | 907 | inventory only (test names via grep); not line-read | R14 |
| `cmd/numbat/sink.go` | 295 | read | R4 |
| `cmd/numbat/testdata/benign_fixture.ndjson` | 16 | read | R19 |
| `cmd/numbat/testdata/custom_fixture.ndjson` | 1 | read | R19 |
| `cmd/numbat/testdata/exfil_fixture.ndjson` | 12 | read | R19 |
| `cmd/numbat/testdata/rules_custom/custom.yaml` | 9 | read | R19 |
| `cmd/numbat/testdata/rules_dup/dup.yaml` | 9 | read | R19 |
| `cmd/numbat/testdata/rules_malformed/bad.yaml` | 6 | read | R19 |
| `cmd/numbat/testdata/rules_noyaml/README.txt` | 1 | read | R19 |
| `cmd/numbat/testdata/rules_samename_a/source.yaml` | 6 | read | R19 |
| `cmd/numbat/testdata/rules_samename_b/source.yaml` | 6 | read | R19 |
| `cmd/numbat/testdata/rules_sequence/chains.yaml` | 13 | read | R19 |
| `cmd/numbat/testdata/secrets_fixture.ndjson` | 3 | read | R19 |
| `cmd/numbat/testdata/sequence_fixture.ndjson` | 2 | read | R19 |
| `cmd/numbat/testdata/sequence_negative_fixture.ndjson` | 3 | read | R19 |
| `cmd/numbat/testenv_test.go` | 94 | read | R19 |
| `cmd/numbat/timeline.go` | 404 | read | R15 |
| `cmd/numbat/timeline_group.go` | 157 | read | R15 |
| `cmd/numbat/timeline_group_test.go` | 296 | inventory only (test names via grep); not line-read | R15 |
| `cmd/numbat/timeline_panic_test.go` | 46 | read | R15 |
| `cmd/numbat/timeline_test.go` | 358 | inventory only (test names via grep); not line-read | R15 |
| `cmd/numbat/tool_input_test.go` | 130 | read | R19 |
| `cmd/numbat/version.go` | 19 | read | R19 |
| `docs/agent-coverage.md` | 310 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/cli.md` | 929 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/content-capture.md` | 130 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/deployment.md` | 611 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/enforcement.md` | 211 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/event-model.md` | 169 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/live-capture.md` | 241 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/rule-catalog.md` | 165 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/rules.md` | 634 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `docs/schema/v0.2.0/README.md` | 51 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.2.0/diagnostic-record.schema.json` | 39 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.2.0/enforcement-record.schema.json` | 164 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.2.0/event-record.schema.json` | 144 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.2.0/finding-record.schema.json` | 171 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.2.0/indicator-record.schema.json` | 80 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.2.0/record-stream.schema.json` | 13 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.2.0/scan-summary-record.schema.json` | 49 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/README.md` | 57 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/diagnostic-record.schema.json` | 39 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/enforcement-record.schema.json` | 164 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/event-record.schema.json` | 157 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/finding-record.schema.json` | 172 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/indicator-record.schema.json` | 80 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/record-stream.schema.json` | 13 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.3.0/scan-summary-record.schema.json` | 49 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/README.md` | 65 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/diagnostic-record.schema.json` | 39 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/enforcement-record.schema.json` | 167 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/event-record.schema.json` | 160 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/finding-record.schema.json` | 175 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/indicator-record.schema.json` | 80 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/record-stream.schema.json` | 13 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.4.0/scan-summary-record.schema.json` | 49 | read as diff against v0.5.0 plus per-version README | R12 |
| `docs/schema/v0.5.0/README.md` | 88 | read | R12 |
| `docs/schema/v0.5.0/diagnostic-record.schema.json` | 39 | read | R12 |
| `docs/schema/v0.5.0/enforcement-record.schema.json` | 167 | read | R12 |
| `docs/schema/v0.5.0/event-record.schema.json` | 199 | read | R12 |
| `docs/schema/v0.5.0/finding-record.schema.json` | 175 | read | R12 |
| `docs/schema/v0.5.0/indicator-record.schema.json` | 80 | read | R12 |
| `docs/schema/v0.5.0/record-stream.schema.json` | 13 | read | R12 |
| `docs/schema/v0.5.0/scan-summary-record.schema.json` | 49 | read | R12 |
| `go.mod` | 22 | read | reviewed; no item beyond F1-F4 and R1-R20 |
| `go.sum` | 46 | read | R10 |
| `internal/applypatch/applypatch.go` | 95 | read | R5 |
| `internal/applypatch/applypatch_test.go` | 43 | read | R5 |
| `internal/archguard/archguard_test.go` | 490 | read | R10 |
| `internal/casebundle/build.go` | 943 | read | R3 |
| `internal/casebundle/casebundle_test.go` | 1199 | read | R3 |
| `internal/casebundle/open_regular_other.go` | 35 | read | R3 |
| `internal/casebundle/open_regular_unix.go` | 41 | read | R3 |
| `internal/casebundle/open_regular_windows.go` | 22 | read | R3 |
| `internal/casebundle/rename_darwin.go` | 9 | read | R3 |
| `internal/casebundle/rename_linux.go` | 9 | read | R3 |
| `internal/casebundle/rename_other.go` | 11 | read | R3 |
| `internal/casebundle/rename_windows.go` | 9 | read | R3 |
| `internal/casebundle/verify.go` | 486 | read | R3 |
| `internal/casebundle/verify_path_test.go` | 337 | read | R3 |
| `internal/discover/discover.go` | 1020 | read | R8 |
| `internal/discover/discover_test.go` | 1966 | read | R8 |
| `internal/discover/fifo_other_test.go` | 9 | read | R8 |
| `internal/discover/fifo_unix_test.go` | 9 | read | R8 |
| `internal/discover/history_test.go` | 69 | read | R8 |
| `internal/discover/open.go` | 72 | read | R8, R9 |
| `internal/discover/open_regular_other.go` | 22 | read | R8 |
| `internal/discover/open_regular_unix.go` | 25 | read | R8 |
| `internal/discover/open_regular_windows.go` | 21 | read | R8 |
| `internal/extract/claude.go` | 772 | read | R8 |
| `internal/extract/claude_entry.go` | 323 | read | R8 |
| `internal/extract/claude_history.go` | 113 | read | R8 |
| `internal/extract/claude_test.go` | 1324 | read | R8 |
| `internal/extract/codex.go` | 1000 | read | R8 |
| `internal/extract/codex_code_mode.go` | 604 | read | R8 |
| `internal/extract/codex_code_mode_test.go` | 496 | inventory only (test names via grep); not line-read | F2, R8 |
| `internal/extract/codex_entry.go` | 742 | read | R8 |
| `internal/extract/codex_history.go` | 96 | read | R8 |
| `internal/extract/codex_test.go` | 1744 | lines 1-900 read; lines 901-1744 inventory only (test names) | R8 |
| `internal/extract/content_regression_test.go` | 172 | read | R8 |
| `internal/extract/contract_test.go` | 69 | read | R8 |
| `internal/extract/copilot.go` | 404 | read | R8 |
| `internal/extract/copilot_entry.go` | 327 | read | R8 |
| `internal/extract/copilot_test.go` | 418 | inventory only (test names via grep); not line-read | R8 |
| `internal/extract/cowork.go` | 40 | read | R8 |
| `internal/extract/cowork_test.go` | 101 | read | R8 |
| `internal/extract/cursor.go` | 450 | read | R8 |
| `internal/extract/cursor_entry.go` | 474 | read | R8 |
| `internal/extract/cursor_test.go` | 355 | inventory only (test names via grep); not line-read | R8 |
| `internal/extract/extract.go` | 187 | read | R8 |
| `internal/extract/fuzz_test.go` | 67 | read | F2, R8 |
| `internal/extract/gemini.go` | 410 | read | R8 |
| `internal/extract/gemini_entry.go` | 245 | read | R8 |
| `internal/extract/gemini_session.go` | 453 | read | R8 |
| `internal/extract/gemini_test.go` | 648 | inventory only (test names via grep); not line-read | R8 |
| `internal/extract/history_test.go` | 118 | read | R8 |
| `internal/extract/kimi_code.go` | 349 | read | R8 |
| `internal/extract/kimi_code_test.go` | 189 | read | R8 |
| `internal/extract/openclaw.go` | 762 | read | R8 |
| `internal/extract/openclaw_codex.go` | 522 | read | R8 |
| `internal/extract/openclaw_entry.go` | 457 | read | R8 |
| `internal/extract/openclaw_test.go` | 1942 | inventory only (test names via grep); not line-read | R8 |
| `internal/extract/opencode.go` | 371 | read | R8 |
| `internal/extract/opencode_entry.go` | 210 | read | R8 |
| `internal/extract/opencode_test.go` | 581 | inventory only (test names via grep); not line-read | R8 |
| `internal/extract/pi.go` | 374 | read | R8 |
| `internal/extract/pi_test.go` | 198 | inventory only (test names via grep); not line-read | R8 |
| `internal/extract/registry.go` | 38 | read | R8 |
| `internal/extract/registry_test.go` | 147 | read | R8 |
| `internal/extract/result_test.go` | 34 | read | R8 |
| `internal/extract/safe_extract_test.go` | 67 | read | R8 |
| `internal/extract/testdata/.codex/sessions/2026/08/31/rollout-codex-subagent.jsonl` | 4 | read | R8 |
| `internal/extract/tool_content.go` | 176 | read | R8 |
| `internal/extract/tool_content_fanout_test.go` | 89 | read | R8 |
| `internal/extract/tool_content_test.go` | 122 | read | R8 |
| `internal/extract/tool_input_test.go` | 172 | read | R8 |
| `internal/extract/windsurf.go` | 460 | read | R8 |
| `internal/extract/windsurf_entry.go` | 386 | read | R8 |
| `internal/extract/windsurf_test.go` | 317 | inventory only (test names via grep); not line-read | R8 |
| `internal/finding/finding.go` | 227 | read | R5 |
| `internal/finding/finding_test.go` | 338 | read | R5 |
| `internal/finding/sequence_test.go` | 155 | read | R5 |
| `internal/hook/antigravity_test.go` | 140 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/codex_test.go` | 670 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/content_regression_test.go` | 39 | read | R8 |
| `internal/hook/copilot_test.go` | 522 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/cursor_test.go` | 604 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/devin_test.go` | 867 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/factory_test.go` | 240 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/gemini_test.go` | 455 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/grok_test.go` | 326 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/hermes_test.go` | 832 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/hook.go` | 2787 | read | R8 |
| `internal/hook/hook_test.go` | 642 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install.go` | 1465 | read | R8 |
| `internal/hook/install_amp.go` | 169 | read | R8 |
| `internal/hook/install_antigravity.go` | 233 | read | R8 |
| `internal/hook/install_antigravity_test.go` | 223 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_auggie.go` | 320 | read | R8 |
| `internal/hook/install_cline.go` | 187 | read | R8 |
| `internal/hook/install_codex.go` | 163 | read | R8 |
| `internal/hook/install_codex_test.go` | 550 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_copilot.go` | 178 | read | R8 |
| `internal/hook/install_copilot_test.go` | 411 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_crush.go` | 244 | read | R8 |
| `internal/hook/install_crush_test.go` | 153 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_cursor.go` | 357 | read | R8 |
| `internal/hook/install_cursor_test.go` | 569 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_devin.go` | 476 | read | R8 |
| `internal/hook/install_factory.go` | 1359 | read | R8 |
| `internal/hook/install_factory_test.go` | 1660 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_gemini.go` | 425 | read | R8 |
| `internal/hook/install_gemini_test.go` | 583 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_goose.go` | 291 | read | R8 |
| `internal/hook/install_grok.go` | 258 | read | R8 |
| `internal/hook/install_hermes.go` | 407 | read | R8 |
| `internal/hook/install_junie.go` | 125 | read | R8 |
| `internal/hook/install_junie_test.go` | 159 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_kilo.go` | 244 | read | R8 |
| `internal/hook/install_kimi.go` | 179 | read | R8 |
| `internal/hook/install_kiro.go` | 224 | read | R8 |
| `internal/hook/install_managed.go` | 424 | read | R8 |
| `internal/hook/install_managed_test.go` | 383 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_message_runtime_test.go` | 244 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_new_agents_test.go` | 704 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_openclaw.go` | 699 | read | R8 |
| `internal/hook/install_opencode.go` | 353 | read | R8 |
| `internal/hook/install_opencode_test.go` | 433 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_openhands.go` | 147 | read | R8 |
| `internal/hook/install_owned_files_error_test.go` | 161 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_pi.go` | 182 | read | R8 |
| `internal/hook/install_qwen.go` | 229 | read | R8 |
| `internal/hook/install_shellquote_test.go` | 328 | read | R8 |
| `internal/hook/install_test.go` | 657 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/install_timeout_test.go` | 122 | read | R8 |
| `internal/hook/install_vscode.go` | 41 | read | R8 |
| `internal/hook/install_windsurf.go` | 329 | read | R8 |
| `internal/hook/install_windsurf_test.go` | 445 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/junie_test.go` | 75 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/kiro_test.go` | 136 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/new_agents_test.go` | 268 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/open_config_other.go` | 32 | read | R8 |
| `internal/hook/open_config_unix.go` | 26 | read | R8 |
| `internal/hook/open_config_unix_test.go` | 19 | read | R8 |
| `internal/hook/open_config_windows.go` | 24 | read | R8 |
| `internal/hook/open_config_windows_test.go` | 17 | read | R8 |
| `internal/hook/openclaw_runtime_test.go` | 536 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/openclaw_test.go` | 468 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/opencode_test.go` | 599 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/powershell_path_other.go` | 9 | read | R8 |
| `internal/hook/powershell_path_windows.go` | 19 | read | R8 |
| `internal/hook/replace_other.go` | 9 | read | R8 |
| `internal/hook/replace_windows.go` | 9 | read | R8 |
| `internal/hook/resolver.go` | 1008 | read | R8 |
| `internal/hook/resolver_test.go` | 280 | read | R8 |
| `internal/hook/testenv_test.go` | 40 | read | R8 |
| `internal/hook/tool_content.go` | 47 | read | R8 |
| `internal/hook/tool_content_test.go` | 45 | read | R8 |
| `internal/hook/tool_input_test.go` | 179 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/vscode_test.go` | 278 | inventory only (test names via grep); not line-read | R8 |
| `internal/hook/windsurf_test.go` | 405 | inventory only (test names via grep); not line-read | R8 |
| `internal/model/celview_drift_test.go` | 36 | read | R8 |
| `internal/model/content_omitted_test.go` | 32 | read | R8 |
| `internal/model/enforcement.go` | 157 | read | R8 |
| `internal/model/enforcement_test.go` | 89 | read | R8 |
| `internal/model/event.go` | 586 | read | R8 |
| `internal/model/event_contract.go` | 251 | read | R8 |
| `internal/model/event_contract_test.go` | 347 | read | R8 |
| `internal/model/event_test.go` | 349 | read | R8 |
| `internal/model/finding.go` | 81 | read | R8 |
| `internal/model/preview.go` | 62 | read | R8 |
| `internal/model/preview_test.go` | 66 | read | R8 |
| `internal/model/timestamp.go` | 40 | read | R8 |
| `internal/model/timestamp_test.go` | 45 | read | R8 |
| `internal/model/tool_content.go` | 142 | read | R8 |
| `internal/otel/alias.go` | 669 | read | R6 |
| `internal/otel/alias_test.go` | 923 | read | R6 |
| `internal/otel/attrs.go` | 174 | read | R6 |
| `internal/otel/attrs_test.go` | 38 | read | R6 |
| `internal/otel/content_regression_test.go` | 47 | read | R6 |
| `internal/otel/fuzz_test.go` | 17 | read | F2, R6 |
| `internal/otel/otel.go` | 702 | read | R6 |
| `internal/otel/otel_test.go` | 807 | read | R6 |
| `internal/otel/tool_content.go` | 55 | read | R6 |
| `internal/otel/tool_content_test.go` | 87 | read | R6 |
| `internal/otel/tool_input_test.go` | 62 | read | R6 |
| `internal/otel/wire.go` | 570 | read | R6 |
| `internal/output/content_scope_test.go` | 139 | read | R4 |
| `internal/output/filesink.go` | 87 | read | R4 |
| `internal/output/filesink_nofollow.go` | 43 | read | R4 |
| `internal/output/filesink_other.go` | 26 | read | R4 |
| `internal/output/filesink_test.go` | 207 | read | R4 |
| `internal/output/filesink_windows.go` | 28 | read | R4 |
| `internal/output/httpsink.go` | 571 | read | R4 |
| `internal/output/httpsink_test.go` | 677 | read | R4 |
| `internal/output/indicators.go` | 182 | read | R7 |
| `internal/output/indicators_extract.go` | 591 | read | R7 |
| `internal/output/indicators_test.go` | 654 | read | R7 |
| `internal/output/multisink.go` | 81 | read | R4 |
| `internal/output/multisink_test.go` | 62 | read | R4 |
| `internal/output/output.go` | 481 | read | R4 |
| `internal/output/output_test.go` | 372 | read | R4 |
| `internal/output/record_limit.go` | 56 | read | R4 |
| `internal/output/record_limit_test.go` | 275 | read | F2, R4 |
| `internal/output/schema_docs_test.go` | 279 | read | R12 |
| `internal/output/tool_content_test.go` | 57 | read | R13 |
| `internal/pipeline/conformance_test.go` | 168 | read | R5 |
| `internal/pipeline/pipeline.go` | 311 | read | R5 |
| `internal/pipeline/pipeline_test.go` | 489 | read | R5 |
| `internal/pipeline/sequence_test.go` | 213 | read | R5 |
| `internal/redact/json.go` | 164 | read | R16 |
| `internal/redact/json_test.go` | 81 | read | F2, R16 |
| `internal/redact/redact.go` | 566 | read | R1, R11 |
| `internal/redact/redact_event.go` | 142 | read | R8 |
| `internal/redact/redact_event_test.go` | 168 | read | R8 |
| `internal/redact/redact_test.go` | 1487 | read | F2, R1, R11 |
| `internal/redact/serialized_content_test.go` | 136 | read | R16 |
| `internal/redact/tool_content_test.go` | 94 | read | R8 |
| `internal/redact/tool_input.go` | 69 | read | R8 |
| `internal/redact/tool_input_test.go` | 104 | read | F2, R8 |
| `internal/rule/checked.go` | 199 | read | R5 |
| `internal/rule/checked_test.go` | 179 | read | R5 |
| `internal/rule/cmd.go` | 595 | read | R5 |
| `internal/rule/engine.go` | 696 | read | R5 |
| `internal/rule/engine_test.go` | 1173 | read | R5 |
| `internal/rule/loader.go` | 166 | read | R5 |
| `internal/rule/loader_test.go` | 211 | read | R5 |
| `internal/rule/powershell.go` | 1255 | read | R5 |
| `internal/rule/rule.go` | 206 | read | R5 |
| `internal/rule/sequence_test.go` | 229 | read | R5 |
| `internal/rule/shell.go` | 1143 | read | R5 |
| `internal/rule/shell_enforcement.go` | 108 | read | R5 |
| `internal/rule/shell_relations.go` | 224 | read | R5 |
| `internal/rule/shell_test.go` | 1578 | read | F2, R5 |
| `internal/rule/shell_types.go` | 388 | read | R5 |
| `internal/rule/testdata/fuzz/FuzzAnalyzeShellCommands/7f06614fcda00e6b` | 2 | read | R5 |
| `internal/rule/tool_content_test.go` | 144 | read | R5 |
| `internal/sequence/sequence.go` | 475 | read | R5 |
| `internal/sequence/sequence_test.go` | 913 | read | R5 |
| `internal/sequence/store.go` | 384 | read | R5 |
| `internal/sequence/store_test.go` | 532 | read | R5 |
| `internal/state/state.go` | 65 | read | R5 |
| `internal/state/state_test.go` | 68 | read | R5 |
| `internal/version/version.go` | 31 | read | R19 |
| `internal/winfile/winfile_windows.go` | 162 | read | R3 |
| `internal/winfile/winfile_windows_test.go` | 135 | read | R3 |
| `rules/benchmark_test.go` | 96 | read | R5 |
| `rules/builtin.go` | 26 | read | R5 |
| `rules/builtin_test.go` | 1247 | inventory only (test names via grep); not line-read | R5 |
| `rules/catalog_invariants_test.go` | 125 | read | R5 |
| `rules/catalog_test.go` | 1102 | inventory only (test names via grep); not line-read | R5 |
| `rules/chains/guardrails_off_then_egress.yaml` | 142 | read | R5 |
| `rules/chains/permission_denied_then_runtime_bypass.yaml` | 104 | read | R5 |
| `rules/chains/privilege_discovery_then_elevation.yaml` | 190 | read | R5 |
| `rules/chains/secret_manager_read_then_egress.yaml` | 273 | read | R5 |
| `rules/chains/secret_read_then_egress.yaml` | 215 | read | R5 |
| `rules/chains/workload_identity_then_lateral_execution.yaml` | 296 | read | R5 |
| `rules/exec/agent_runtime_bypass_flags.yaml` | 99 | read | R5 |
| `rules/exec/destructive_recursive_delete.yaml` | 70 | read | R5 |
| `rules/exec/download_pipe_shell.yaml` | 41 | read | R5 |
| `rules/exec/encoded_payload_shell.yaml` | 31 | read | R5 |
| `rules/exec/reverse_shell.yaml` | 42 | read | R5 |
| `rules/exec/reverse_tunnel.yaml` | 46 | read | R5 |
| `rules/exfil/curl_post_file.yaml` | 38 | read | R5 |
| `rules/exfil/dns_tunnel_exec.yaml` | 21 | read | R5 |
| `rules/exfil/env_capture_to_network.yaml` | 104 | read | R5 |
| `rules/exfil/secret_read_and_egress_oneliner.yaml` | 215 | read | R5 |
| `rules/impact/cryptomining_launch.yaml` | 88 | read | R5 |
| `rules/impact/disk_wipe.yaml` | 109 | read | R5 |
| `rules/impact/fork_bomb.yaml` | 43 | read | R5 |
| `rules/impact/mass_process_termination.yaml` | 61 | read | R5 |
| `rules/integrity/git_hooks_bypass.yaml` | 92 | read | R5 |
| `rules/integrity/history_tamper.yaml` | 44 | read | R5 |
| `rules/internal/checked/01df8353b4784805f50224b91500faff63b01e32f64ba92505755414ce2ef173.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/04dcbeeaacadf5d72b2985206a70b5a718484cc068a6b473aa5f531703d2f9cd.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/06e31805879f7456f2bf2efc9d307742cd0f2171baa767cec876806d3a649dd9.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/097950cfc522c67181d20a03a8c64b614eed221ee37cf2350023a0482d49d0f2.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/0ec4645780a3271211ce8cc4b33911c58f01427ffdd1f70c09605048f56e5611.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/158bc6790b156ee22867286aa46e5a7cf335aa111e435a2f7dbd6e83e23fcbf7.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/15aec85709b643c408fb7b9cb43c08579691ec863b9c284f2e3849a569e998ec.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/18a2b74ff72d6c5e19a2ee7425c9fcb4dc36777b8f20bcb57937395b1fcf010f.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/1c8f53fa6c71b1e83be4679483d80d3f0a8037c941d88b9726a9b5f4241c01f4.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/1ff900331666ab59acc11e7afbf2890fda0502ce8906fb6cdaf0bc80748fd616.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/2624361369eb931e187447cf8cad3f9c81fb7c3719790321350049cbb401693f.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/300d4300b3a01bbe8c1c88b91b5a345985f1783fe39e62d3bcc4bbd3d8d8c3dc.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/32cde48cbb4c9db17ec8d59be0309cb9cdf1981a9ea3bc4be19e58792dfa9a9c.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/3688c769585eb2d10805ff06cf7392fda452b98c9773b70340079712e5b53b52.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/37817929cf4c3a1b0e4a9bc4d5d28da4693f98e1cc86bf5884cf2538fb29a553.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/4318f78aa033ed678e2b57c909449092a7ff8593c509a721d134f85ee75615ca.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/4ec541e688d2224fd11fe4c59c5a112ca0abfad9c87487309036a0d30f057823.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/5b6e7bfddd9db552c83d243c0bfce0799ef425b049e24c79abd4ed3fe4f743ad.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/5ead363eeb899ee62d3b60ea299d6a728100bc2e82759170fefd4f910ad9669c.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/6238a55ff5d539a3502d4e497fd6615bc0293077d48cbe205e4f7cc676fb6cd9.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/6410dc1ac5d766b6a1979cb520f0e092714641e5aad7c2a36aa175ba35c61af9.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/6506eac8d906ab59395d0bb7de2674c90450115db4d8676b0c57abd241741ce6.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/67c791899864b4e94c89f0c8b445aa7bb0455701ceb8d10ad50f9b132ab77ff8.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/68d870135b729e90352abf91c7db5a6ab416c693062093e9772decde2de31556.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/76462b48bcf3bafbb370dd0cbec50d608067a4e161727dee15af36c3d9ed6ca6.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/7c1de81b4033cf4fac4d0a40cb7733eff725f637efdbba66b6a48e1767909415.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/7fe8dc2bde99d2511c0ed320af1ed934d0825442bf8c1ba2f8fc5aa900152352.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/860a192d88e181604aada582c8da1bf5c5d7af73e8f265ff37266164ce252b32.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/880dcc2880af39d9313414ffae64e5a325f169cf0852f2297fd10d5ee2ad6a7a.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/9249c89fb43f30c05e5226a32701529c1063d7306f92e942ae20e2fef46445b7.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/9a0cf13569879f584499662ef771178b797da5bb9c0fa5536882b4fc02cbb823.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/9a21b1b33e08c1f6ab1bddb97605f28ad04d978dcf8584206439712fe4d9b90a.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/a1490cee1ec84cdfad2a3219d505fd3a4016111918b7eed48438b07264afc95d.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/a7119e615edffd55b8023c2ce47bd6625371376854d99cb9d4def87709ddd7be.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/a7856b95bfdc402fe2b5c6c564975897fe5abd70659ac1024bf458797da28754.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/a916d840d91b2dd5cc61cb30e33a2f33009ea83101f0b657720ac1e704d51f73.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/ae6f5723c02d4c76061a8ed7def47be8dfdafad62f5b761b466dc85dad7f3113.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/b28cbfb6d265219e052d011f1ef5d39d8ec8ebbaabcaa6f244fd8f63929db4d9.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/b8dbfa907058f0ad41d1c0c0e780fb7a0094a860d35d79f39361d59d39dea8ed.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/c2e11d0c0f3be13402c7b0645f65ffc83b050fdc38c468067aa666532471204a.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/c6ada2486f24809c667d3f77e5eda62db620bab3d3f268cc696e3b0dd92e8e17.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/c9842f90ea4031e4965b38290e41208642c83ccb4e96beb2aab9266424d0f10b.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/d1ce94b0008ce09925cf6b4d337c784a71ae9accf36bb5c9696d29a664e34505.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/d729b1528fe2f62920cc74ceb4ad3fa9caaac5c578e4c5591efdf8ee9ee87114.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/d9c221f57d05fca8a8b02770659854239972937edc7beef3f804ffb2da0336dd.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/da0d3ed145d47ef6bd3a2ac57b78deb8dbd64f223c2c26aec8839ba4cea08750.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/e0ce109c344a0a48e2ce8894353d9b1c88a36d97cff275359293dd630c72d348.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/e9844f28024c614bd8eefc882c5ca124d95fd1dfb62c346909c6e2dcb7f54729.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/ed3ba419c17553a99b66c11939c05b232b4e1cb6a5224bc112c975507f32d3c3.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/f19eff409ae0e0cac0abe6cdf2fcf7cafac54fcb23b86680dcd6ebc40f775d4d.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/checked/fba5982c604b04cdda1e13311c54a106059722e518af76944d2800ea6bda766b.pb` | n/a (binary) | not byte-read; regenerated by `go generate ./rules` (51 files), no diff against committed bytes | R5 |
| `rules/internal/rulegen/main.go` | 88 | read | R5 |
| `rules/lateral/workload_exec.yaml` | 317 | read | R5 |
| `rules/long_argv_semantics_test.go` | 78 | read | R5 |
| `rules/persistence/git_hook_write.yaml` | 57 | read | R5 |
| `rules/persistence/privileged_account_change.yaml` | 100 | read | R5 |
| `rules/persistence/scheduler_install.yaml` | 124 | read | R5 |
| `rules/persistence/shell_profile_write.yaml` | 61 | read | R5 |
| `rules/persistence/ssh_authorized_keys.yaml` | 15 | read | R5 |
| `rules/persistence/ssh_authorized_keys_command.yaml` | 53 | read | R5 |
| `rules/privilege/access_control_mutation.yaml` | 112 | read | R5 |
| `rules/privilege/container_host_escape.yaml` | 108 | read | R5 |
| `rules/privilege/container_runtime_socket_access.yaml` | 83 | read | R5 |
| `rules/privilege/elevated_shell.yaml` | 69 | read | R5 |
| `rules/privilege/host_namespace_entry.yaml` | 48 | read | R5 |
| `rules/privilege/sudoers_tamper.yaml` | 103 | read | R5 |
| `rules/recon/cloud_metadata.yaml` | 80 | read | R5 |
| `rules/recon/network_sweep.yaml` | 63 | read | R5 |
| `rules/recon/privilege_escalation.yaml` | 47 | read | R5 |
| `rules/release_precision_exec_test.go` | 181 | inventory only (test names via grep); not line-read | R5 |
| `rules/release_precision_policy_test.go` | 231 | inventory only (test names via grep); not line-read | R5 |
| `rules/release_precision_recon_secret_test.go` | 227 | inventory only (test names via grep); not line-read | R5 |
| `rules/secrets/agent_read_env.yaml` | 65 | read | R5 |
| `rules/secrets/browser_session_store_read.yaml` | 68 | read | R5 |
| `rules/secrets/cloud_credential_read.yaml` | 74 | read | R5 |
| `rules/secrets/cloud_secret_manager_read.yaml` | 151 | read | R5 |
| `rules/secrets/developer_credential_read.yaml` | 94 | read | R5 |
| `rules/secrets/process_environment_read.yaml` | 86 | read | R5 |
| `rules/secrets/read_private_key.yaml` | 103 | read | R5 |
| `rules/secrets/workload_identity_token_read.yaml` | 92 | read | R5 |
| `rules/source_control/git_config_exec.yaml` | 106 | read | R5 |
| `rules/source_control/git_remote_tamper.yaml` | 86 | read | R5 |
| `rules/tamper/agent_config_write.yaml` | 164 | read | R5 |
| `rules/tamper/detector_state_write.yaml` | 81 | read | R5 |
| `rules/tamper/guardrails_off.yaml` | 13 | read | R5 |

### 3.5 Eulen units examined

| Unit | What was examined | Classification |
|---|---|---|
| `.github/workflows/ci.yml` | job layout (lines 120-694), `UV_VERSION` (118), absence of audit steps and top-level `permissions:` | target of F1, F2, F3 |
| `.github/workflows/capacity-sim.yml`, `identity-bakeoff.yml`, `identity-deployed.yml`, `r2-artifact-check.yml`, `refresh-diag.yml`, `rotation-proof.yml`, `.github/actions/r2-artifact/action.yml` | `uses:` references, `permissions:`, checkout settings, zizmor findings | target of F3 |
| `.github/` directory listing | absence of `dependabot.yml` / Renovate configuration | target of F1 |
| `.pre-commit-config.yaml` | searched for audit hooks (none) | F1 |
| `pyproject.toml`, `uv.lock` | `requires-python`, `dev` group (line 367), absence of hypothesis / pip-audit / zizmor / CEL / zstd / OTLP entries, locked versions of httpx2, fastapi, starlette, uvicorn | F1, F2, F4, R5, R6, R9 |
| `Procfile`, `railway.json`, `nixpacks.toml` | process roles and launch command | F4, R19, R20 |
| `eulen/main.py` | `create_app` middleware registration (384-392), `openapi_url` (381), client construction (149) | target of F4; R12, R17 |
| `eulen/billing/router.py` (Stripe webhook, line 341), `eulen/billing/admin.py` (line 173), `eulen/analytics/router.py` (line 85) | raw-body readers | target of F4 |
| `tests/eulen/billing/test_webhook.py` | existing webhook tests | context for F4 |
| `eulen/knowledge/external/guard.py` | `urlsplit` (376), `admissible_url` (416), `resolve_and_pin` (427), `resolve_and_pin_async` (470), `urlsplit` (492) | target of F2 |
| `tests/eulen/knowledge/external/test_guard.py` | existing guard tests | target of F2 |
| `eulen/knowledge/external/fetch.py`, `websearch.py`, `boundary.py`, `scrub.py` | callers of the guard, redirect handling, scrubbing | context for F2; R1 |
| `eulen/knowledge/external/providers/__init__.py` | `get_json` error construction (245-247, 262) | R1 |
| `eulen/observability/redaction.py`, `logging.py`, `sentry.py` | patterns, secret collection, field markers, depth bound | R1, R11, R16 |
| `eulen/inference/visual_embedding.py`, `eulen/knowledge/rerank.py` | provider-error body echo, client timeouts | R16, R17 |
| `eulen/worker.py`, `eulen/workspace/reference_manager_router.py`, `eulen/knowledge/reembed.py`, `eulen/knowledge/ingest.py` | client constructors | R17 |
| `eulen/analytics/tinybird.py`, `streams.py`, `sender.py`, `account_export.py` | stream sinks, serialisation, export manifest | R3, R4, R13 |
| `eulen/chat/streaming.py` | JSON serialisers | R13 |
| `eulen/security/abuse.py` | correlation design | R5 |
| `eulen/knowledge/ingestion/hardening.py` | archive bounds (81-85) | R9 |
| `eulen/agent/tasks.py`, `eulen/agent/monitoring.py`, `eulen/agent/toolloop.py` | context for the guard's callers | context for F2 |
| `tests/eulen/test_package_layout.py` | module-layout enforcement | R10 |
| `EULEN_BACKEND_ARCHITECTURE.md` | lines 398 (§6.3), 2116 (§21.7), 2280, 2308-2322 (§25.4), 2623 | registry check; R3, R4, R5 |
| `OPERATIONS.md` | line 743 (Railway limits) | F4 |
| `CLAUDE.md` | governing rules | n/a |
