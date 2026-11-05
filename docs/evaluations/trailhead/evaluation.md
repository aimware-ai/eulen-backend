# Trail-Code evaluation

| | |
|---|---|
| Source | https://github.com/trailhq/Trail-Code (package `@nanonets/graft` 0.23.0, `@trailhq/trail-code`) |
| Source revision examined | `ead585b2707055f47f1e97d9b0d4209af5285805` ("Trail-code 0.23.0, and init no longer leaves a graft/ folder (#623)") |
| Source licence | MIT (`LICENSE`; `package.json` `license`) |
| Source nature | TypeScript CLI that builds a tree-sitter code graph and a git-tracked markdown "learnings" store for coding agents (README.md:8-20, 92-101) |
| Target examined | `aimware-ai/eulen-backend` `main` at `6e97525fdd88f49730d69082d7fad23a363eec60` |
| Target runtime (declared) | Python `>=3.13,<3.14` (`pyproject.toml`); executed with Python 3.13.16, `uv sync --frozen --no-group ingest` |
| Other tools executed | PostgreSQL 16.15 (local, text-search configs `english`/`arabic`); zizmor 1.31.1 (`--offline`); asyncpg (project dependency) |
| Examination date | 2026-10-16 |

Two findings were proven (F1, F2). Twenty-three items are rejected (section 2).

---

## 1. Findings

### F1 — Per-candidate absolute match strength from idf-weighted query-term coverage

**What is useful.** A value in [0, 1] attached to each retrieved candidate: the share of the query's discriminating terms (each weighted by corpus inverse document frequency) that the candidate carries. It is computed from corpus-wide statistics and does not depend on the other candidates in the result set. The source uses it as a calibrated gate — inject or skip a retrieval pack (`src/claude/format.ts`) and admit or exclude a scope from federation (`src/ask/fuse.ts`).

**Where in the source.**
- `src/ask/ask.ts:223-238` — `idfFromDf` / `computeIdf`: `idf(t) = ln(1 + N / (1 + df(t)))`. https://github.com/trailhq/Trail-Code/blob/ead585b2707055f47f1e97d9b0d4209af5285805/src/ask/ask.ts#L223-L238
- `src/ask/ask.ts:431-472` — `matchedIdfShare`: sum of `idf` over query terms present in a candidate field divided by the sum over all query terms; `strongShare` restricts it to the name field. https://github.com/trailhq/Trail-Code/blob/ead585b2707055f47f1e97d9b0d4209af5285805/src/ask/ask.ts#L431-L472
- `src/ask/ask.ts:597-600` (`dfltIdf`, weight of a term the corpus never saw), `src/ask/ask.ts:1197-1198` (top hit's `coverage` / `coverageStrong` returned with the result).
- `src/ask/fuse.ts:88-108` — `STRONG_FLOOR = 0.1`, `HIGH_FLOOR = 0.5`, with the stated reason that the gate is on "absolute, scale-invariant floors, NOT a raw-lexical-score ratio" and the recorded calibration (single incidental body-token collision ≈ 0.29, genuine matches ≥ 0.45). https://github.com/trailhq/Trail-Code/blob/ead585b2707055f47f1e97d9b0d4209af5285805/src/ask/fuse.ts#L88-L108
- `src/claude/format.ts:176-186` — recorded incident behind the change from a single 0.15 floor to the two-clause gate: a prompt measuring 0.165 / strong 0.033 cleared 0.15 and injected three test files for a question answered elsewhere. `src/claude/format.ts:227-243` — the gate (`relevantRetrieval`).
- `src/ask/fuse.ts:21-29` and `test/ask-scope-comparability.test.ts:1-60` — issue #117: normalising each partition by its own best hit pins every partition's top result at ≈1.0 regardless of match quality; recorded measurement: 73% of missed files fell in that bucket across four repositories.

**Why.** In `eulen/knowledge/ranking.py`, `blend` (336-367) divides each arm's scores by the maximum over the candidate set (`_normalised`, 322-333) and then applies `LEXICAL_WEIGHT = 0.45` / `VECTOR_WEIGHT = 0.55`. The lexical component of the best candidate is therefore 0.45 for every query that has at least one lexical match, whatever the strength of that match. Coverage supplies a per-candidate strength value that is not relative to the set.

**How (idea, to be written natively).** For a query in language L: take the query's lexemes under the language's text-search configuration; for each candidate chunk compute `Σ idf(l)` over query lexemes present in the chunk's `search_vector`, divided by `Σ idf(l)` over all query lexemes, with `idf(l) = ln(1 + N_L / (1 + df_L(l)))` over the chunks of language L.

**Proof (executed).**
- Data: `eval/gold/v2` — `corpus.jsonl` (215 documents, 403 chunks, at most 2 chunks per document), `pairs.jsonl` (211 queries: 106 `en`, 105 `ar`; each names one relevant chunk).
- Lexical arm reproduced as in production: chunk `tsvector` built with the configuration of the document's language (`retrieval_text_search_config_en = "english"`, `_ar = "arabic"`, `config/base.py:756,763`), GIN index; query = `plainto_tsquery` with `&` replaced by `|` (`eulen/knowledge/text.py:145-168`); candidates = chunks matching the query, ordered by `ts_rank_cd` descending, ties by id; top-1 taken.
- Conditions per query: *answerable* = full corpus; *unanswerable* = the pair's relevant document excluded. An empty candidate set scores 0.
- Signals on the top-1 candidate: raw `ts_rank_cd`; `ts_rank_cd` with PostgreSQL normalisation flag 32 (`rank/(rank+1)`); coverage as defined above (idf over the 215-document gold corpus, per language); and the shipped max-normalised lexical component (1.0 in both conditions by construction).
- Statistic: AUC of the 211 answerable values against the 211 unanswerable values (ties count 0.5); 95% interval from 1000 bootstrap resamples of queries, seed 7.

| Subset | Queries | Top-1 is the relevant document (answerable) | Raw `ts_rank_cd` AUC [95% CI] | `ts_rank_cd` flag 32 AUC | Coverage AUC [95% CI] | Max-normalised lexical AUC |
|---|---|---|---|---|---|---|
| English | 106 | 0.943 | 0.9117 [0.8753, 0.9464] | 0.9117 | 0.9805 [0.9611, 0.9943] | 0.5 |
| Arabic | 105 | 0.581 | 0.6191 [0.5867, 0.6529] | 0.6191 | 0.7681 [0.7165, 0.8264] | 0.5 |
| All | 211 | 0.763 | 0.6925 [0.6658, 0.7236] | 0.6925 | 0.8636 [0.8280, 0.8996] | 0.5 |

Coverage exceeds raw `ts_rank_cd` in both languages with non-overlapping intervals. Executed `ranking.blend` (commit `6e97525`) on a candidate set with lexical scores (0.60, 0.20) / vector scores (0.82, 0.55) returned (1.0, 0.5189); on a set with lexical (0.0008, 0.0003) / vector (0.11, 0.07) it returned (1.0, 0.5188).

**References.** Trail-Code issue #117 (cited at `src/ask/fuse.ts:21-29`); PostgreSQL `ts_rank_cd` documentation for the normalisation flags.

**Exact target point in our project.**
- `eulen/knowledge/ranking.py`: `Candidate` (116-136), `lexical_arm` (211-242, the select that would also return matched-lexeme data), `_normalised` / `blend` (322-367), `rank` (385-442).
- `eulen/knowledge/models.py:566` (`corpus_chunks.search_vector`) and `eulen/knowledge/corpus.py:145` (`add_chunk`), `eulen/knowledge/lifecycle.py:102` (`supersede`) — where per-language lexeme document-frequency statistics would be written and retired.
- `config/base.py:546` (`retrieval_relevance_floor`, default 0.05); `tests/eulen/knowledge/test_ranking.py:211-226`; evaluation harness `eulen/knowledge/evaluation/` and `eval/gold/v2/` (no unanswerable queries present).

**Adoption type: deep engineering.** The work entails: (1) a persisted per-language lexeme document-frequency table with an Alembic migration (a schema change, `CLAUDE.md` §8.7) maintained on chunk write and supersession, with a backfill; (2) returning matched-lexeme data from the lexical query and extending `Candidate`; (3) changing what `blend` / `rank` and `retrieval_relevance_floor` mean, then re-deriving the floor with §10.13's harness, which first needs an unanswerable-query set it does not contain. It exceeds an enhancement or native rewrite because it adds persisted statistics and changes the scoring contract that `eval/launch/*.json` records and `test_ranking.py` assert against.

**[DECIDED] / [OPEN] check.** `EULEN_BACKEND_ARCHITECTURE.md` §10.5 fixes the stage order (hybrid candidates → silo boost → credibility → rerank); a signal inside stage 1/2 does not change it. The arm weights are "delegated engineering" (`ranking.py:75-90`). No [DECIDED] or [OPEN] item is conflicted or closed.

---

### F2 — GitHub Actions supply-chain hardening: SHA-pinned actions, least-privilege `permissions`, `persist-credentials: false`, Dependabot for `github-actions`

**What is useful.** Every third-party action referenced by commit SHA with a version comment; a workflow-level read-only `permissions` block; `persist-credentials: false` on every checkout; Dependabot configured for the `github-actions` ecosystem.

**Where in the source.**
- `.github/workflows/ci.yml:9` (`permissions`), `:29,:65` (checkout pinned to `3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1`), `:31,:67` (`persist-credentials: false`), `:34,:70` (`setup-node` pinned).
- `.github/workflows/codeql.yml:11,:17,:24-34`; `.github/workflows/scorecard.yml:9,:14,:22-41`.
- `.github/dependabot.yml:9-12` — `package-ecosystem: github-actions`, weekly.
- Of the 22 `uses:` lines in the source's workflows and composite action, the 21 remote references are SHA-pinned; the other 1 is a local path (`blast.yml`).

**Why.** Our six workflows that read repository secrets (77 `secrets.` references in `ci.yml`, `identity-bakeoff.yml`, `identity-deployed.yml`, `r2-artifact-check.yml`, `refresh-diag.yml`, `rotation-proof.yml`) execute actions referenced by mutable tags.

**How.** Replace tag references with `<sha> # vX.Y.Z`; add `permissions: contents: read` at workflow level and widen per job; set `persist-credentials: false` on `actions/checkout`; add a `github-actions` entry to `.github/dependabot.yml`.

**Proof (executed).** `zizmor 1.31.1 --offline` over `.github` at `6e97525`: `unpinned-uses` 34, `excessive-permissions` 17, `artipacked` 18. The same rules over the source's `.github` at `ead585b`: 0, 0, 0 (its remaining findings are `dangerous-triggers` 1, `dependabot-cooldown` 2, `self-repository` 1).

**References.** zizmor audit documentation (`unpinned-uses`, `excessive-permissions`, `artipacked`); `ci.yml:118` in our repository already pins `UV_VERSION` with the stated reason "the lockfile is only a guarantee if the resolver that reads it is the one that wrote it".

**Exact target point in our project.** `.github/workflows/{ci,capacity-sim,identity-bakeoff,identity-deployed,r2-artifact-check,refresh-diag,rotation-proof}.yml` (`uses:` lines, workflow-level `permissions`, checkout steps); `.github/actions/r2-artifact/action.yml`; new `.github/dependabot.yml`.

**Adoption type: enhancement** (configuration written natively; the Actions pinned and the zizmor linter are third-party, used as tools only; zizmor is MIT-licensed and not added to the project).

**[DECIDED] / [OPEN] check.** `EULEN_BACKEND_ARCHITECTURE.md` §29.1 specifies GitHub Actions gating lint → type-check → test → build ([ARCHITECTURE]); it contains no decision on action pinning or permissions. No conflict.

---

## 2. Rejected

| ID | Item | Source location | Proof of rejection |
|---|---|---|---|
| R1 | Recovering a forced tool call's payload from message content when a gateway ignores `tool_choice` | `src/ai/llm/recover-tool.ts:26-94`; `src/ai/crux.ts:159-172`; `src/ai/synthesize.ts:568-581` | `grep -rn tool_choice eulen tools tests config --include=*.py` returns 0 lines: our wire never forces a tool. Structured output uses `response_format` with a `json_object` retry and `json-repair` (`eulen/inference/structured.py:78-90,189,264-272`; `pyproject.toml`). No file in the repository records a provider returning tool calls as message text. |
| R2 | Error-driven request-parameter downgrade (object `tool_choice` → `required`, `max_tokens` → `max_completion_tokens`, drop `temperature`, `reasoning_effort: none` after a DeepSeek-v4 forced-`tool_choice` refusal) | `src/ai/llm/openai.ts:75-131,188-220` | Our body is built for one fixed route (`eulen/inference/client.py:605-633`): `max_tokens` always set, `reasoning_effort` via `extra_body`, `tools` and `temperature` optional, no `tool_choice`. The refusal condition (forced `tool_choice` under thinking) cannot occur on our wire. |
| R3 | Consecutive-failure / terminal-error cut-off for batch LLM passes (`LlmFailureGate`) | `src/ai/failure.ts:223-294`; `src/graph/enrich.ts:143-217`; `src/context/build.ts:188-229` | Our model calls pass through the admission circuit breaker (`eulen/inference/admission.py:1-60,181-211`); recurring tasks pause at `monitoring_max_consecutive_failures` (`config/base.py:1578`, `eulen/agent/tasks.py:1146-1152`). Our ingestion has no multi-item LLM pass: model use there is one transcription per recorded upload (`eulen/knowledge/ingestion/transcribe.py:1-40`), and batch book ingestion uses OCR and embedding calls (`eulen/knowledge/ingestion/batch.py`). |
| R4 | Fusing partitions by a shared normalisation denominator instead of reciprocal-rank fusion | `src/ask/fuse.ts:1-42,203-260,325-415`; `src/graph/workspace.ts` header | `eulen/knowledge/external/fusion.py:1-40` fuses provider rankings for one query by RRF because, per its docstring, providers publish no common score scale; the remedy requires comparable raw scores. Corpus rungs score one query over one table (`EULEN_BACKEND_ARCHITECTURE.md:901`, "single query against `corpus_chunks`"), so no partition fusion occurs there. |
| R5 | Novelty gate that drops hits already injected in the session | `src/claude/format.ts:188-243` | Our retrieved passages (region B2) are re-emitted every grounded turn and are not part of the message surface (region C) (`EULEN_BACKEND_ARCHITECTURE.md:564-566`); dropping a previously seen passage would remove it from this turn's context without leaving it in history. |
| R6 | File-first round-robin / per-file bounded selection | `src/ask/file-selection.ts:1-71`; `src/ask/file-rank.ts`; `src/ask/ask.ts:1153-1163` | The only labelled set (`eval/gold/v2`) has 403 chunks over 215 documents, at most 2 per document, so within-rung per-document crowding is not measurable on it; no measured gain. Cross-rung duplicate documents are already dropped (`eulen/knowledge/retrieval.py:146,183-185`). |
| R7 | Extraction accepted only when cited quotes are found verbatim in two or more source sessions | `src/notes/cold-start.ts:435-499`; `src/notes/pr-reviews.ts:270` | `eval/launch/memory_parameters.json` `decisions.extraction.stages.holdout`: production arm `P1e-ranked` and `P1c-similar` both `false_add_rate` 0.0 and `poisoning_acceptance_rate` 0.0 over 192 calls each; extraction input is restricted to the student's own user-role turn (`eulen/memory/lifecycle.py:247-266`). No measured defect for the check to remove. |
| R8 | Credential/e-mail scrubbing of text before it is persisted | `src/notes/cold-start.ts:502-514` | Our `Redactor` (`eulen/observability/redaction.py:139`) and `eulen/knowledge/external/scrub.py` exist; a remembered fact is derived from a student turn that is already retained verbatim and indefinitely in `messages` (`scrub.py:24`), so the derived fact adds no new retention. |
| R9 | Client-side anonymous telemetry: event/property allowlist, bucketed values, local queue, daily flush, `DO_NOT_TRACK` | `src/telemetry/*` (11 files); `TELEMETRY.md` | Our analytics are server-side typed rows (`eulen/analytics/streams.py:50-56` `StreamRow.as_row`; closed `Activity` enum, `eulen/analytics/activity.py`); there is no installed client that emits events. |
| R10 | Work queue that replaces queued work per key | `src/app/queue.ts:282-337` | Our queue is `arq`; duplicate dispatch is already collapsed by `_job_id` (`eulen/chat/conductor.py:627`, `eulen/billing/router.py:394`, `eulen/scheduler.py:145`). No job whose correct behaviour is newest-only was found. |
| R11 | Running blocking work in a child process so the HTTP server keeps answering | `src/app/review-process.ts` | Our blocking work is offloaded with `asyncio.to_thread` (`eulen/data/objects.py:33`, `eulen/knowledge/ingestion/upload.py:296,311`, `eulen/agent/monitoring.py:210`) and CPU-heavy ingestion/export runs in separate process roles (`Procfile`). |
| R12 | HMAC-signed expiring page links; GitHub webhook signature check; installation-token cache | `src/app/pages.ts`; `src/app/identity.ts:172-280` | Downloads use presigned object-store URLs (`eulen/workspace/export_router.py:51`); webhooks are Stripe's, verified by the SDK (`eulen/billing/router.py:347`); `grep -rni hub-signature eulen` returns 0. |
| R13 | Code graph: tree-sitter extraction, LSP enrichment, edge resolution, personalised PageRank, structural queries, grep-by-coupling, blast radius, cluster naming, graph viewers, model-written-label sanitiser | `src/graph/*`, `src/graph/queries/*.scm`, `src/ask/graphrank.ts`, `src/ask/ask.ts:303-408`, `src/search/*`, `src/blast/*`, `src/viz/*`, `viewer/*`, `src/context/{node-file,check,map-dir}.ts` | Eulen ingests documents, not source code: `grep -rl "tree_sitter\|tree-sitter" eulen tools config --include=*.py` returns 0 files (the `uv.lock` entries are transitive of `docling`). Diagram labels are already escaped and rendered with `securityLevel: 'strict'` (`eulen/workspace/diagrams.py:21,302,607-614`). |
| R14 | Coding-agent host integration: hooks, statusline, shims, skill templates, MCP server, host registry, retraction, self-update, vendor workspace sync, CLI | `src/claude/*`, `src/hosts/*`, `src/mcp/*`, `src/cloud/*`, `src/skills/*`, `src/cli*.ts`, `src/brand.ts`, `src/upkeep*.ts`, `src/engine.ts`, `src/index.ts`, `src/bin/*`, `.claude/helpers/*`, `.claude/skills/graft/SKILL.md` | Eulen is an HTTP backend with no agent-host integration: `grep -rli mcp eulen --include=*.py` returns 0 files. |
| R15 | Learnings stored as write-once markdown files in the git tree, plus mining of past sessions and PR reviews at init, plus diff-vs-learnings check | `src/notes/*`, `src/check/*`, `src/cloud/diff.ts` (notes.ts:15-16 "One file per session and never edited after it's written") | **Conflicts with [DECIDED] `EULEN_MEMORY_ARCHITECTURE.md`** (Status line 3; §2.1 `user_memories` rows in Postgres; §2.2 student edit and real `DELETE`; §2.3 ADD/UPDATE/DELETE/NOOP lifecycle). Past-session mining has no counterpart input: extraction reads only the student's current turn (`eulen/memory/lifecycle.py:35-41,247-266`). |
| R16 | "Tokens saved" / "faster PR" credit lines, price table, README benchmark tables | `src/notes/notes.ts:454-611`; `src/context/savings.ts`; `src/context/price.ts`; `README.md:33-46,321-420` | Estimates and author-run coding-agent benchmarks (SWE-bench Verified 50 instances, 162 runs, PocketBase 15 tasks) on a domain Eulen does not serve; not reproducible here; `CLAUDE.md` §5.2/§6 bar unverified claims in outward copy. |
| R17 | `.claude/proven-config.json` tuned retrieval policy (`alpha 0.3`, `subjectWeight 1`, `mmrLambda 0.5`, `bodyWeight 1.5`, `typePenaltyFactor 0.5`) | `.claude/proven-config.json`; `.claude/.proven-config-version` | Schema `ruflo.proven-config/v1`; no file in the source references it (`grep -rn proven-config` over the tree matches only the file itself); benchmark corpus `ADR-081-labelled-v1` (hash `sha256:2f700b5c…`) is not in the repository; we have no MMR stage (`grep -rniw mmr eulen` returns 0). |
| R18 | YAML-only front-matter parsing that disables gray-matter's `---js` engines | `src/util/front-matter.ts` | `grep -rniE "frontmatter|front_matter" eulen --include=*.py` returns 0 lines. |
| R19 | Local sidecar state: atomic JSON write, stale-lock reclaim, POSIX path normalisation, UTF-16 source decoding, source-tree walk | `src/util/{state,paths,source,id}.ts`; `src/ingest/fs.ts` | Our state is in Postgres/Redis/object storage; we maintain no local sidecar files or source-tree walk. |
| R20 | Deployment and policy artefacts | `Dockerfile`, `.dockerignore`, `deploy/apprunner.sh`, `docs/github-app.md`, `.env.example`, `SECURITY.md` | Different runtime (Node 22) and host (AWS App Runner); our deployment is Railway (`EULEN_BACKEND_ARCHITECTURE.md:195`, [DECIDED]) via `Procfile`, `railway.json`, `nixpacks.toml`. |
| R21 | CI jobs other than F2's elements: Windows and Node-24 matrix, blast-radius PR comment workflows, `graft-blast` action, CodeQL (`javascript-typescript` only), OpenSSF Scorecard | `.github/workflows/{ci,blast,blast-cache,blast-pages}.yml`, `.github/workflows/{codeql,scorecard}.yml`, `.github/actions/graft-blast/action.yml` | Our CI is Linux amd64 only by design (`.github/workflows/ci.yml` header); the blast workflows serve R13; CodeQL and Scorecard were not executed here, so no demonstrated value. |
| R22 | npm packaging, publish and viewer-build scripts | `scripts/*` | Node packaging of the source's own CLI; no mechanism applicable to a Python service. |
| R23 | Content-hash cache of LLM results with periodic checkpoint flush; empty LLM result never cached as success | `src/graph/enrich.ts:49-54,210-216`; `src/context/build.ts:124-275` | Equivalent exists: ingestion is "keyed on content and on the pipeline" (`eulen/knowledge/ingestion/batch.py` docstring) and OCR progress is checkpointed per page (`eulen/knowledge/ingestion/checkpoint.py:1-12`). |

---

## 3. Coverage ledger

Units: 373 tracked files at commit ead585b (src 173, test 149, other 51). Read in full: 50 source files. Partial reads: 15. Header comment only: the remaining `src/` files, covered additionally by the keyword scan below. Test-case count by pattern: 1411. Disposition column: `F` = Findings entry, `R` = Rejected entry, `n/a` = no transferable mechanism found.

| Unit | Classification | Method | Disposition |
|---|---|---|---|
| `.claude/.proven-config-version` | committed Claude Code configuration | read in full (1 lines) | R17 |
| `.claude/helpers/graft-hooks.cjs` | committed Claude Code configuration | not read; generated by src/claude/shim-template.ts / skill-template.ts (headers read) (116 lines) | R14 |
| `.claude/helpers/graft-statusline.cjs` | committed Claude Code configuration | not read; generated by src/claude/shim-template.ts / skill-template.ts (headers read) (116 lines) | R14 |
| `.claude/proven-config.json` | committed Claude Code configuration | read in full (42 lines) | R17 |
| `.claude/skills/graft/SKILL.md` | committed Claude Code configuration | not read; generated by src/claude/shim-template.ts / skill-template.ts (headers read) (150 lines) | R14 |
| `.dockerignore` | deployment / policy documents | read in full (10 lines) | R20 |
| `.env.example` | deployment / policy documents | listed only (67 lines); not read | R20 |
| `.github/actions/graft-blast/action.yml` | CI / repository automation | not read; zizmor 1.31.1 --offline rule output and `uses:` grep only (202 lines) | R21 |
| `.github/dependabot.yml` | CI / repository automation | read in full (12 lines) | F2 (pattern source) / R21 |
| `.github/workflows/blast-cache.yml` | CI / repository automation | not read; zizmor 1.31.1 --offline rule output and `uses:` grep only (63 lines) | R21 |
| `.github/workflows/blast-pages.yml` | CI / repository automation | not read; zizmor 1.31.1 --offline rule output and `uses:` grep only (304 lines) | R21 |
| `.github/workflows/blast.yml` | CI / repository automation | not read; zizmor 1.31.1 --offline rule output and `uses:` grep only (54 lines) | R21 |
| `.github/workflows/ci.yml` | CI / repository automation | first 120 lines read; permissions/uses/persist-credentials grep; zizmor 1.31.1 --offline (79 lines) | F2 (pattern source) / R21 |
| `.github/workflows/codeql.yml` | CI / repository automation | read in full (34 lines); zizmor 1.31.1 --offline | F2 (pattern source) / R21 |
| `.github/workflows/scorecard.yml` | CI / repository automation | read in full (43 lines); zizmor 1.31.1 --offline | F2 (pattern source) / R21 |
| `.gitignore` | repository metadata / documentation | listed only (33 lines); not read | n/a (no mechanism) |
| `.ignore` | repository metadata / documentation | listed only (5 lines); not read | n/a (no mechanism) |
| `.mailmap` | repository metadata / documentation | listed only (24 lines); not read | n/a (no mechanism) |
| `CHANGELOG.md` | repository metadata / documentation | lines 1-60 read; keyword grep (deepseek, deepinfra, reasoning, tool_choice, fireworks, openrouter, retry, 429, gateway, provider, quota, truncat) (766 lines) | n/a (no mechanism) |
| `CREDITS.md` | repository metadata / documentation | lines 1-40 read (25 lines) | n/a (no mechanism) |
| `Dockerfile` | deployment / policy documents | read in full (75 lines) | R20 |
| `LICENSE` | repository metadata / documentation | first 5 lines read (21 lines) | n/a (no mechanism) |
| `README.md` | repository metadata / documentation | read: heading list, lines 1-120, 330-470 (838 lines) | R16 (claims); R13/R14/R15 (descriptions) |
| `SECURITY.md` | deployment / policy documents | read in full (18 lines) | R20 |
| `TELEMETRY.md` | repository metadata / documentation | lines 1-30 read (164 lines) | n/a (no mechanism) |
| `assets/graft-hook-blast-radius-demo.gif` | binary media | binary media: type and size only (17593393 bytes); content not inspected | n/a (no mechanism) |
| `assets/graft-viz-demo.gif` | binary media | binary media: type and size only (15360796 bytes); content not inspected | n/a (no mechanism) |
| `assets/trail-code-banner-dark.png` | binary media | binary media: type and size only (87552 bytes); content not inspected | n/a (no mechanism) |
| `assets/trail-code-banner.png` | binary media | binary media: type and size only (87855 bytes); content not inspected | n/a (no mechanism) |
| `assets/trail-code-how-it-works-dark.webp` | binary media | binary media: type and size only (1773748 bytes); content not inspected | n/a (no mechanism) |
| `assets/trail-code-how-it-works.webp` | binary media | binary media: type and size only (1747230 bytes); content not inspected | n/a (no mechanism) |
| `deploy/apprunner.sh` | deployment / policy documents | read in full (96 lines) | R20 |
| `docs/github-app.md` | deployment / policy documents | name and line count only (166 lines); not read | R20 |
| `package-lock.json` | repository metadata / documentation | structure only: lockfileVersion 3, 101 package entries counted; content not audited | n/a (no mechanism) |
| `package.json` | repository metadata / documentation | read in full (105 lines) | n/a (no mechanism) |
| `scripts/build-viewer.mjs` | build / publish scripts | first 25-60 lines read (44 lines) | R22 |
| `scripts/graph-quality.mjs` | build / publish scripts | first 25-60 lines read (117 lines) | R22 |
| `scripts/pack-trail.mjs` | build / publish scripts | first 25-60 lines read (53 lines) | R22 |
| `scripts/postinstall.mjs` | build / publish scripts | first 25-60 lines read (65 lines) | R22 |
| `scripts/run-tests.mjs` | build / publish scripts | first 25-60 lines read (60 lines) | R22 |
| `scripts/stamp-telemetry-key.mjs` | build / publish scripts | first 25-60 lines read (53 lines) | R22 |
| `scripts/tally-audit.mjs` | build / publish scripts | first 25-60 lines read (140 lines) | R22 |
| `src/ai/crux.ts` | LLM batch passes over source code | read in full (203 lines) | R1 |
| `src/ai/failure.ts` | LLM batch passes over source code | read in full (91 lines) | R3, R23 |
| `src/ai/llm/anthropic.ts` | LLM transport adapters | read in full (158 lines) | n/a (no mechanism) |
| `src/ai/llm/factory.ts` | LLM transport adapters | read in full (64 lines) | n/a (no mechanism) |
| `src/ai/llm/litellm.ts` | LLM transport adapters | read in full (54 lines) | n/a (no mechanism) |
| `src/ai/llm/openai.ts` | LLM transport adapters | read in full (279 lines) | R2 |
| `src/ai/llm/orcarouter.ts` | LLM transport adapters | read in full (54 lines) | n/a (no mechanism) |
| `src/ai/llm/recover-tool.ts` | LLM transport adapters | read in full (103 lines) | R1 |
| `src/ai/llm/types.ts` | LLM transport adapters | read in full (126 lines) | n/a (no mechanism) |
| `src/ai/providers.ts` | LLM batch passes over source code | read in full (117 lines) | n/a (no mechanism) |
| `src/ai/summarize.ts` | LLM batch passes over source code | read in full (51 lines) | n/a (no mechanism) |
| `src/ai/synthesize.ts` | LLM batch passes over source code | read in full (172 lines) | R1 |
| `src/app/checkout.ts` | GitHub App PR-review service | read in full (260 lines) | R11, R12 (domain: GitHub App) |
| `src/app/events.ts` | GitHub App PR-review service | read in full (95 lines) | R11, R12 (domain: GitHub App) |
| `src/app/identity.ts` | GitHub App PR-review service | read in full (122 lines) | R12 |
| `src/app/main.ts` | GitHub App PR-review service | read in full (65 lines) | R11, R12 (domain: GitHub App) |
| `src/app/pages.ts` | GitHub App PR-review service | read in full (208 lines) | R12 |
| `src/app/queue.ts` | GitHub App PR-review service | read in full (78 lines) | R10 |
| `src/app/review-process.ts` | GitHub App PR-review service | read in full (269 lines) | R11 |
| `src/app/review-worker.ts` | GitHub App PR-review service | header comment (first 14-28 lines) only (109 lines); remainder covered by keyword scan | R11, R12 (domain: GitHub App) |
| `src/app/review.ts` | GitHub App PR-review service | header comment (first 14-28 lines) only (173 lines); remainder covered by keyword scan | R11, R12 (domain: GitHub App) |
| `src/app/server.ts` | GitHub App PR-review service | read in full (158 lines) | R11, R12 (domain: GitHub App) |
| `src/ask/ask.ts` | code-search ranking | read in full (1580 lines) | F1 (lines 223-238, 431-472, 597-600, 1197-1198) |
| `src/ask/file-rank.ts` | code-search ranking | partial: lines 1-80 of 246, plus declaration index by grep | R6 |
| `src/ask/file-selection.ts` | code-search ranking | read in full (71 lines) | R6 |
| `src/ask/fuse.ts` | code-search ranking | read in full (415 lines) | F1 (lines 77-108); R4 |
| `src/ask/graphrank.ts` | code-search ranking | partial: lines 1-50 of 187, plus declaration index by grep | R13 |
| `src/ask/index-file.ts` | code-search ranking | partial: lines 1-60 of 159, plus declaration index by grep | R13 |
| `src/bin/graft.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (8 lines); remainder covered by keyword scan | R14 |
| `src/bin/trail.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (6 lines); remainder covered by keyword scan | R14 |
| `src/blast/blast-cli.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (193 lines); remainder covered by keyword scan | R13 |
| `src/blast/blast.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (541 lines); remainder covered by keyword scan | R13 |
| `src/blast/diff.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (237 lines); remainder covered by keyword scan | R13 |
| `src/blast/evidence.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (192 lines); remainder covered by keyword scan | R13 |
| `src/blast/modules.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (98 lines); remainder covered by keyword scan | R13 |
| `src/blast/name.ts` | blast radius (git diff x code graph) | read in full (302 lines) | R13 |
| `src/blast/owners.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (311 lines); remainder covered by keyword scan | R13 |
| `src/blast/render.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (452 lines); remainder covered by keyword scan | R13 |
| `src/blast/viz.ts` | blast radius (git diff x code graph) | header comment (first 14-28 lines) only (222 lines); remainder covered by keyword scan | R13 |
| `src/brand.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (269 lines); remainder covered by keyword scan | R14 |
| `src/check/learning-edits.ts` | diff-vs-learnings check | read in full (63 lines) | R15 |
| `src/check/local-check.ts` | diff-vs-learnings check | partial: lines 1-140 of 897, plus declaration index by grep | R15 |
| `src/check/types.ts` | diff-vs-learnings check | read in full (22 lines) | R15 |
| `src/claude/build-progress.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (83 lines); remainder covered by keyword scan | R14 |
| `src/claude/format.ts` | coding-agent host wiring | partial: lines 1-28, 174-207 and 224-257 read; remainder not read (327 lines) | F1 (lines 176-186, 227-243); R5 |
| `src/claude/hook-layers.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (68 lines); remainder covered by keyword scan | R14 |
| `src/claude/hooks.ts` | coding-agent host wiring | partial: lines 1-80 of 739, plus declaration index by grep | R14 |
| `src/claude/init.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (272 lines); remainder covered by keyword scan | R14 |
| `src/claude/paths.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (25 lines); remainder covered by keyword scan | R14 |
| `src/claude/session-metrics.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (214 lines); remainder covered by keyword scan | R14 |
| `src/claude/settings-merge.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (273 lines); remainder covered by keyword scan | R14 |
| `src/claude/shim-template.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (224 lines); remainder covered by keyword scan | R14 |
| `src/claude/skill-template.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (317 lines); remainder covered by keyword scan | R14 |
| `src/claude/state.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (111 lines); remainder covered by keyword scan | R14 |
| `src/claude/stats.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (26 lines); remainder covered by keyword scan | R14 |
| `src/claude/statusline.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (38 lines); remainder covered by keyword scan | R14 |
| `src/claude/sync-run.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (41 lines); remainder covered by keyword scan | R14 |
| `src/claude/tally.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (204 lines); remainder covered by keyword scan | R14 |
| `src/cli-epilogue.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (86 lines); remainder covered by keyword scan | R14 |
| `src/cli-meta.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (171 lines); remainder covered by keyword scan | R14 |
| `src/cli-picker.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (516 lines); remainder covered by keyword scan | R14 |
| `src/cli.ts` | CLI / packaging / self-update | header and `.command(` inventory by grep; body not read (2379 lines) | R14 |
| `src/cloud/diff.ts` | diff-vs-learnings check | header comment (first 14-28 lines) only (68 lines); remainder covered by keyword scan | R15 |
| `src/cloud/nudge.ts` | vendor workspace sync | header comment (first 14-28 lines) only (329 lines); remainder covered by keyword scan | R14 |
| `src/cloud/workspace-sync.ts` | vendor workspace sync | header comment (first 14-28 lines) only (272 lines); remainder covered by keyword scan | R14 |
| `src/cloud/workspace.ts` | vendor workspace sync | header comment (first 14-28 lines) only (267 lines); remainder covered by keyword scan | R14 |
| `src/context/build.ts` | context-graph build / savings estimates | read in full (467 lines) | R3, R23 |
| `src/context/check.ts` | context-graph build / savings estimates | header comment (first 14-28 lines) only (185 lines); remainder covered by keyword scan | R13 |
| `src/context/map-dir.ts` | context-graph build / savings estimates | header comment (first 14-28 lines) only (65 lines); remainder covered by keyword scan | R13 |
| `src/context/node-file.ts` | context-graph build / savings estimates | header comment (first 14-28 lines) only (389 lines); remainder covered by keyword scan | R13 |
| `src/context/price.ts` | context-graph build / savings estimates | header comment (first 14-28 lines) only (100 lines); remainder covered by keyword scan | R16 |
| `src/context/savings.ts` | context-graph build / savings estimates | header comment (first 14-28 lines) only (157 lines); remainder covered by keyword scan | R16 |
| `src/engine.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (162 lines); remainder covered by keyword scan | R14 |
| `src/graph/bindings.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (727 lines); remainder covered by keyword scan | R13 |
| `src/graph/build.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (472 lines); remainder covered by keyword scan | R13 |
| `src/graph/cards.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (316 lines); remainder covered by keyword scan | R13 |
| `src/graph/check.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (215 lines); remainder covered by keyword scan | R13 |
| `src/graph/container.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (213 lines); remainder covered by keyword scan | R13 |
| `src/graph/enrich.ts` | code graph (tree-sitter / LSP) | read in full (311 lines) | R3, R23 |
| `src/graph/extract-cache.ts` | code graph (tree-sitter / LSP) | partial: lines 1-80 of 227, plus declaration index by grep | R13 |
| `src/graph/extract.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (2544 lines); remainder covered by keyword scan | R13 |
| `src/graph/fingerprint.ts` | code graph (tree-sitter / LSP) | partial: lines 1-70 of 196, plus declaration index by grep | R13 |
| `src/graph/generic.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (584 lines); remainder covered by keyword scan | R13 |
| `src/graph/invariants.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (78 lines); remainder covered by keyword scan | R13 |
| `src/graph/load.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (115 lines); remainder covered by keyword scan | R13 |
| `src/graph/lsp/client.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (177 lines); remainder covered by keyword scan | R13 |
| `src/graph/lsp/enrich.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (140 lines); remainder covered by keyword scan | R13 |
| `src/graph/lsp/registry.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (49 lines); remainder covered by keyword scan | R13 |
| `src/graph/map.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (350 lines); remainder covered by keyword scan | R13 |
| `src/graph/native.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (187 lines); remainder covered by keyword scan | R13 |
| `src/graph/queries/c.scm` | tree-sitter query data | line count only (13 lines); not read | R13 |
| `src/graph/queries/c_sharp.scm` | tree-sitter query data | line count only (19 lines); not read | R13 |
| `src/graph/queries/clojure.scm` | tree-sitter query data | line count only (58 lines); not read | R13 |
| `src/graph/queries/cpp.scm` | tree-sitter query data | line count only (23 lines); not read | R13 |
| `src/graph/queries/dart.scm` | tree-sitter query data | line count only (42 lines); not read | R13 |
| `src/graph/queries/elixir.scm` | tree-sitter query data | line count only (54 lines); not read | R13 |
| `src/graph/queries/java.scm` | tree-sitter query data | line count only (20 lines); not read | R13 |
| `src/graph/queries/kotlin.scm` | tree-sitter query data | line count only (43 lines); not read | R13 |
| `src/graph/queries/lua.scm` | tree-sitter query data | line count only (36 lines); not read | R13 |
| `src/graph/queries/nix.scm` | tree-sitter query data | line count only (32 lines); not read | R13 |
| `src/graph/queries/php.scm` | tree-sitter query data | line count only (40 lines); not read | R13 |
| `src/graph/queries/ruby.scm` | tree-sitter query data | line count only (65 lines); not read | R13 |
| `src/graph/queries/rust.scm` | tree-sitter query data | line count only (41 lines); not read | R13 |
| `src/graph/queries/scala.scm` | tree-sitter query data | line count only (66 lines); not read | R13 |
| `src/graph/queries/solidity.scm` | tree-sitter query data | line count only (43 lines); not read | R13 |
| `src/graph/queries/swift.scm` | tree-sitter query data | line count only (51 lines); not read | R13 |
| `src/graph/refresh.ts` | code graph (tree-sitter / LSP) | partial: lines 1-70 of 274, plus declaration index by grep | R13 |
| `src/graph/relations.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (20 lines); remainder covered by keyword scan | R13 |
| `src/graph/resolve.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (657 lines); remainder covered by keyword scan | R13 |
| `src/graph/root.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (45 lines); remainder covered by keyword scan | R13 |
| `src/graph/scopes.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (348 lines); remainder covered by keyword scan | R13 |
| `src/graph/seed.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (228 lines); remainder covered by keyword scan | R13 |
| `src/graph/source-files.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (120 lines); remainder covered by keyword scan | R13 |
| `src/graph/traverse-cli.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (243 lines); remainder covered by keyword scan | R13 |
| `src/graph/traverse.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (245 lines); remainder covered by keyword scan | R13 |
| `src/graph/types.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (132 lines); remainder covered by keyword scan | R13 |
| `src/graph/workspace-cli.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (158 lines); remainder covered by keyword scan | R13 |
| `src/graph/workspace.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (725 lines); remainder covered by keyword scan | R13 |
| `src/graph/write.ts` | code graph (tree-sitter / LSP) | header comment (first 14-28 lines) only (90 lines); remainder covered by keyword scan | R13 |
| `src/hosts/antigravity.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (61 lines); remainder covered by keyword scan | R14 |
| `src/hosts/claude-global.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (217 lines); remainder covered by keyword scan | R14 |
| `src/hosts/codex-hooks.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (89 lines); remainder covered by keyword scan | R14 |
| `src/hosts/config-write.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (71 lines); remainder covered by keyword scan | R14 |
| `src/hosts/cursor-hooks.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (114 lines); remainder covered by keyword scan | R14 |
| `src/hosts/init.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (119 lines); remainder covered by keyword scan | R14 |
| `src/hosts/instructions.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (82 lines); remainder covered by keyword scan | R14 |
| `src/hosts/mcp-config.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (284 lines); remainder covered by keyword scan | R14 |
| `src/hosts/plan.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (100 lines); remainder covered by keyword scan | R14 |
| `src/hosts/registry.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (185 lines); remainder covered by keyword scan | R14 |
| `src/hosts/retract.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (544 lines); remainder covered by keyword scan | R14 |
| `src/hosts/sections.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (150 lines); remainder covered by keyword scan | R14 |
| `src/index.ts` | CLI / packaging / self-update | header comment (first 14-28 lines) only (46 lines); remainder covered by keyword scan | R14 |
| `src/ingest/fs.ts` | source-tree walk | header comment (first 14-28 lines) only (347 lines); remainder covered by keyword scan | R19 |
| `src/mcp/instructions.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (59 lines); remainder covered by keyword scan | R14 |
| `src/mcp/server.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (155 lines); remainder covered by keyword scan | R14 |
| `src/mcp/tool-names.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (50 lines); remainder covered by keyword scan | R14 |
| `src/mcp/tools.ts` | coding-agent host wiring | header comment (first 14-28 lines) only (330 lines); remainder covered by keyword scan | R14 |
| `src/notes/ask-notes.ts` | learnings store (git-tracked markdown files) | read in full (22 lines) | R15 |
| `src/notes/branches.ts` | learnings store (git-tracked markdown files) | partial: lines 1-60 of 331, plus declaration index by grep | R15 |
| `src/notes/cold-start.ts` | learnings store (git-tracked markdown files) | read in full (636 lines) | R7, R8, R15 |
| `src/notes/edit-overlap.ts` | learnings store (git-tracked markdown files) | partial: lines 1-60 of 239, plus declaration index by grep | R15 |
| `src/notes/git-facts.ts` | learnings store (git-tracked markdown files) | read in full (112 lines) | R15 |
| `src/notes/home.ts` | learnings store (git-tracked markdown files) | partial: lines 1-60 of 454, plus declaration index by grep | R15 |
| `src/notes/notes.ts` | learnings store (git-tracked markdown files) | read in full (611 lines) | R15, R16 |
| `src/notes/pr-reviews.ts` | learnings store (git-tracked markdown files) | partial: lines 1-60 of 408, plus declaration index by grep | R7, R15 |
| `src/notes/repo-trail.ts` | learnings store (git-tracked markdown files) | read in full (109 lines) | R15 |
| `src/notes/session-cost.ts` | learnings store (git-tracked markdown files) | read in full (276 lines) | R15 |
| `src/search/grep-cli.ts` | grep over code graph | header comment (first 14-28 lines) only (120 lines); remainder covered by keyword scan | R13 |
| `src/search/grep.ts` | grep over code graph | header comment (first 14-28 lines) only (215 lines); remainder covered by keyword scan | R13 |
| `src/skills/skills.ts` | agent skills / takeaways | header comment (first 14-28 lines) only (418 lines); remainder covered by keyword scan | R14 |
| `src/telemetry/contract.ts` | client-side anonymous telemetry | read in full (269 lines) | R9 |
| `src/telemetry/flush.ts` | client-side anonymous telemetry | read in full (76 lines) | R9 |
| `src/telemetry/gate.ts` | client-side anonymous telemetry | read in full (83 lines) | R9 |
| `src/telemetry/identity.ts` | client-side anonymous telemetry | read in full (99 lines) | R9 |
| `src/telemetry/index.ts` | client-side anonymous telemetry | read in full (17 lines) | R9 |
| `src/telemetry/key.ts` | client-side anonymous telemetry | read in full (52 lines) | R9 |
| `src/telemetry/notice.ts` | client-side anonymous telemetry | read in full (94 lines) | R9 |
| `src/telemetry/queue.ts` | client-side anonymous telemetry | read in full (128 lines) | R9 |
| `src/telemetry/send.ts` | client-side anonymous telemetry | read in full (91 lines) | R9 |
| `src/telemetry/sessions.ts` | client-side anonymous telemetry | read in full (112 lines) | R9 |
| `src/telemetry/track.ts` | client-side anonymous telemetry | read in full (160 lines) | R9 |
| `src/upkeep-run.ts` | CLI / packaging / self-update | partial: lines 1-80 of 122, plus declaration index by grep | R14 |
| `src/upkeep.ts` | CLI / packaging / self-update | partial: lines 1-120 of 318, plus declaration index by grep | R14 |
| `src/util/browser.ts` | utility | header comment (first 14-28 lines) only (12 lines); remainder covered by keyword scan | R19 |
| `src/util/front-matter.ts` | utility | read in full (24 lines) | R18 |
| `src/util/id.ts` | utility | read in full (16 lines) | R19 |
| `src/util/paths.ts` | utility | read in full (72 lines) | R19 |
| `src/util/source.ts` | utility | read in full (10 lines) | R19 |
| `src/util/spinner.ts` | utility | header comment (first 14-28 lines) only (63 lines); remainder covered by keyword scan | R19 |
| `src/util/state.ts` | utility | read in full (204 lines) | R19 |
| `src/viz/assemble.ts` | graph viewer | header comment (first 14-28 lines) only (183 lines); remainder covered by keyword scan | R13 |
| `src/viz/export.ts` | graph viewer | header comment (first 14-28 lines) only (143 lines); remainder covered by keyword scan | R13 |
| `src/viz/serve.ts` | graph viewer | header comment (first 14-28 lines) only (149 lines); remainder covered by keyword scan | R13 |
| `test/app-checkout.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/app-events.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/app-identity.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/app-pages.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/app-review-process-probe.ts` | tests | test-case count by pattern (0); bodies not read | per module under test |
| `test/app-review-process.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/app-server.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/ask-file-rank.test.ts` | tests | test-case count by pattern (11); bodies not read | per module under test |
| `test/ask-file-selection.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/ask-fusion.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/ask-index.test.ts` | tests | test-case count by pattern (12); bodies not read | per module under test |
| `test/ask-scope-comparability.test.ts` | tests | test-case count by pattern (9); first 60 lines read | per module under test |
| `test/ask.test.ts` | tests | test-case count by pattern (39); bodies not read | per module under test |
| `test/blast-name.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/blast-owners.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/blast-render.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/blast-viz.test.ts` | tests | test-case count by pattern (10); bodies not read | per module under test |
| `test/blast.test.ts` | tests | test-case count by pattern (11); bodies not read | per module under test |
| `test/claude-format.test.ts` | tests | test-case count by pattern (24); bodies not read | per module under test |
| `test/claude-hook-layers.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/claude-hooks.test.ts` | tests | test-case count by pattern (33); bodies not read | per module under test |
| `test/claude-init-workspace.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/claude-init.test.ts` | tests | test-case count by pattern (18); bodies not read | per module under test |
| `test/claude-paths.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/claude-settings-merge.test.ts` | tests | test-case count by pattern (16); bodies not read | per module under test |
| `test/claude-shim-resolve.test.ts` | tests | test-case count by pattern (12); bodies not read | per module under test |
| `test/claude-shim-template.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/claude-skill-template.test.ts` | tests | test-case count by pattern (1); bodies not read | per module under test |
| `test/claude-state.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/claude-stats.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/claude-statusline.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/claude-tally.test.ts` | tests | test-case count by pattern (17); bodies not read | per module under test |
| `test/cli-deep-failure.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/cli-meta.test.ts` | tests | test-case count by pattern (11); bodies not read | per module under test |
| `test/cli-picker.test.ts` | tests | test-case count by pattern (34); bodies not read | per module under test |
| `test/container-extract.test.ts` | tests | test-case count by pattern (10); bodies not read | per module under test |
| `test/context-checkpoint.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/context-only-dir.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/context.test.ts` | tests | test-case count by pattern (33); bodies not read | per module under test |
| `test/covers.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/front-matter.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/generic-extract.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/generic-node24-probe.ts` | tests | test-case count by pattern (0); bodies not read | per module under test |
| `test/generic-node24.test.ts` | tests | test-case count by pattern (1); bodies not read | per module under test |
| `test/graft-to-trail.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/graph-bindings.test.ts` | tests | test-case count by pattern (14); bodies not read | per module under test |
| `test/graph-cross-language.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/graph-enrich-checkpoint.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/graph-enrich-failures.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/graph-enrich-pending.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/graph-enrich-quality.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/graph-extract-dedup.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/graph-follow-nested-repos.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/graph-follow-submodules.test.ts` | tests | test-case count by pattern (1); bodies not read | per module under test |
| `test/graph-go.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/graph-include-dir.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/graph-incremental.test.ts` | tests | test-case count by pattern (18); bodies not read | per module under test |
| `test/graph-invariants.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/graph-java.test.ts` | tests | test-case count by pattern (36); bodies not read | per module under test |
| `test/graph-languages.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/graph-load.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/graph-map.test.ts` | tests | test-case count by pattern (20); bodies not read | per module under test |
| `test/graph-native-fallback.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/graph-only-dir.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/graph-php.test.ts` | tests | test-case count by pattern (17); bodies not read | per module under test |
| `test/graph-posix-paths.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/graph-python.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/graph-r-classes.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/graph-r-phase3.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/graph-r-phase4.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/graph-r-phase5.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/graph-r.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/graph-references.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/graph-refresh.test.ts` | tests | test-case count by pattern (20); bodies not read | per module under test |
| `test/graph-resolve-typed.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/graph-root.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/graph-scopes.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/graph-seed.test.ts` | tests | test-case count by pattern (12); bodies not read | per module under test |
| `test/graph-swift.test.ts` | tests | test-case count by pattern (20); bodies not read | per module under test |
| `test/graph-traverse-cli.test.ts` | tests | test-case count by pattern (14); bodies not read | per module under test |
| `test/graph-traverse.test.ts` | tests | test-case count by pattern (24); bodies not read | per module under test |
| `test/graph-workspace-include-dir.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/graph-write.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/graphrank.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/helpers.ts` | tests | test-case count by pattern (0); bodies not read | per module under test |
| `test/hosts-antigravity.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/hosts-claude-global.test.ts` | tests | test-case count by pattern (10); bodies not read | per module under test |
| `test/hosts-codex-hooks.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/hosts-config-write.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/hosts-cursor-hooks.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/hosts-init.test.ts` | tests | test-case count by pattern (22); bodies not read | per module under test |
| `test/hosts-instructions.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/hosts-mcp-config.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/hosts-plan.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/hosts-registry.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/hosts-retract.test.ts` | tests | test-case count by pattern (25); bodies not read | per module under test |
| `test/hosts-sections.test.ts` | tests | test-case count by pattern (10); bodies not read | per module under test |
| `test/hosts-trail.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/ingest-fs.test.ts` | tests | test-case count by pattern (17); bodies not read | per module under test |
| `test/litellm-adapter.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/llm-adapters.test.ts` | tests | test-case count by pattern (12); bodies not read | per module under test |
| `test/llm-ops.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/lsp-enrich.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/mcp-server.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/mcp-tools.test.ts` | tests | test-case count by pattern (24); bodies not read | per module under test |
| `test/orcarouter-adapter.test.ts` | tests | test-case count by pattern (4); bodies not read | per module under test |
| `test/paths.test.ts` | tests | test-case count by pattern (7); bodies not read | per module under test |
| `test/price.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/reference-scale-probe.ts` | tests | test-case count by pattern (0); bodies not read | per module under test |
| `test/regression-single-repo.test.ts` | tests | test-case count by pattern (1); bodies not read | per module under test |
| `test/savings.test.ts` | tests | test-case count by pattern (11); bodies not read | per module under test |
| `test/search-grep.test.ts` | tests | test-case count by pattern (13); bodies not read | per module under test |
| `test/session-metrics.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/supported-extensions.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/telemetry-contract.test.ts` | tests | test-case count by pattern (18); bodies not read | per module under test |
| `test/telemetry-gate.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/telemetry-identity.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/telemetry-install.test.ts` | tests | test-case count by pattern (5); bodies not read | per module under test |
| `test/telemetry-notice.test.ts` | tests | test-case count by pattern (12); bodies not read | per module under test |
| `test/telemetry-queue.test.ts` | tests | test-case count by pattern (10); bodies not read | per module under test |
| `test/telemetry-send.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/telemetry-sessions.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/trail-check-diff.test.ts` | tests | test-case count by pattern (1); bodies not read | per module under test |
| `test/trail-check-learning-edits.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/trail-check-local.test.ts` | tests | test-case count by pattern (15); bodies not read | per module under test |
| `test/trail-cloud.test.ts` | tests | test-case count by pattern (10); bodies not read | per module under test |
| `test/trail-cold-start.test.ts` | tests | test-case count by pattern (16); bodies not read | per module under test |
| `test/trail-edit-overlap.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/trail-home.test.ts` | tests | test-case count by pattern (17); bodies not read | per module under test |
| `test/trail-init-layout.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/trail-learnings-committed.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/trail-map-dir.test.ts` | tests | test-case count by pattern (6); bodies not read | per module under test |
| `test/trail-name.test.ts` | tests | test-case count by pattern (23); bodies not read | per module under test |
| `test/trail-note-ask.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/trail-note-mentions.test.ts` | tests | test-case count by pattern (1); bodies not read | per module under test |
| `test/trail-notes.test.ts` | tests | test-case count by pattern (26); bodies not read | per module under test |
| `test/trail-nudge.test.ts` | tests | test-case count by pattern (9); bodies not read | per module under test |
| `test/trail-pr-reviews.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/trail-prompt-notes.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/trail-skills.test.ts` | tests | test-case count by pattern (11); bodies not read | per module under test |
| `test/trail-spelling.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/upkeep-hooks.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/upkeep.test.ts` | tests | test-case count by pattern (19); bodies not read | per module under test |
| `test/utf16-source.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/util-state.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/viz-assemble.test.ts` | tests | test-case count by pattern (2); bodies not read | per module under test |
| `test/viz-export.test.ts` | tests | test-case count by pattern (8); bodies not read | per module under test |
| `test/viz-serve.test.ts` | tests | test-case count by pattern (3); bodies not read | per module under test |
| `test/workspace.test.ts` | tests | test-case count by pattern (23); bodies not read | per module under test |
| `tsconfig.json` | repository metadata / documentation | listed only (22 lines); not read | n/a (no mechanism) |
| `viewer/data.ts` | graph viewer | name and line count only (183 lines); not read | R13 |
| `viewer/detail.ts` | graph viewer | name and line count only (147 lines); not read | R13 |
| `viewer/graph.ts` | graph viewer | name and line count only (379 lines); not read | R13 |
| `viewer/index.html` | graph viewer | name and line count only (49 lines); not read | R13 |
| `viewer/main.ts` | graph viewer | name and line count only (322 lines); not read | R13 |
| `viewer/style.css` | graph viewer | name and line count only (154 lines); not read | R13 |
| `viewer/tree.ts` | graph viewer | name and line count only (66 lines); not read | R13 |
| `viewer/tsconfig.json` | graph viewer | name and line count only (14 lines); not read | R13 |

### Examination procedures applied

1. Full read of every source file that holds a candidate generic mechanism (LLM transport, retrieval ranking and fusion, learnings store, telemetry, queue/pages/identity of the GitHub App, state and path utilities, LLM batch caching and checkpointing, cluster naming).
2. Keyword scan over every `src/**/*.ts` file not read in full for: backoff, retry, retries, debounce, throttle, ttl, dedup, levenshtein, tf-idf, bm25, embedding, cosine, similarity, rerank, prompt, temperature, stopword, stemm, summariz, llm, anthropic, openai. Files with hits: 50 (hit counts: `claude/hooks.ts` 27, `cli.ts` 23, `engine.ts` 19, `check/local-check.ts` 14, `index.ts` 10, `graph/build.ts` 9, `claude/format.ts` 8, `viz/serve.ts` 7, `graph/check.ts` 7, `claude/tally.ts` 7, and 40 files with 1-5). Every hit line in all 50 files was printed and inspected; `blast/name.ts` was read in full.
3. Executed: a probe of `eulen.knowledge.ranking.blend` (F1); the coverage experiment over `eval/gold/v2` on a local PostgreSQL 16.15 (F1); `zizmor 1.31.1 --offline --format json` over `.github` in both repositories (F2); `git ls-files` inventory of the source (373 files).
4. Cross-checked against the target by `grep` / direct reads of: `eulen/inference/{client,structured,admission}.py`, `eulen/memory/lifecycle.py`, `eulen/knowledge/{ranking,retrieval,text}.py`, `eulen/knowledge/external/{fusion,candidate_ranking,scrub}.py`, `eulen/analytics/{streams,activity}.py`, `eulen/workspace/{diagrams,export_router}.py`, `eulen/billing/router.py`, `eulen/agent/{tasks,toolloop,monitoring}.py`, `eval/launch/memory_parameters.json`, `eval/gold/v2/*`, `.github/workflows/*`, `EULEN_BACKEND_ARCHITECTURE.md`, `EULEN_MEMORY_ARCHITECTURE.md`.

### Unverified or not measured

- F1 was measured on the lexical arm only; the vector arm was not measured.
- F1 was run on PostgreSQL 16.15; the repository's CI image is `pgvector/pgvector:pg18` and the production Railway database version was not queried.
- F1's query population is the gold set's article-title queries; student-question queries were not measured.
- F1's unanswerable condition is simulated by excluding the relevant document; no natively unanswerable queries exist in the gold set.
- F2: that Dependabot updates SHA-pinned references carrying `# vX.Y.Z` comments is taken from the source's configuration, not executed here. Availability of CodeQL and Dependabot on the target repository's plan was not queried.
- Source `test/` bodies were not read and the source's test suite was not executed. README benchmark figures were not reproduced.
- `package-lock.json` content was not audited for vulnerabilities; binary media under `assets/` were not inspected beyond type and size.
- `src/graph/queries/*.scm`, `viewer/*`, `.claude/helpers/*`, `.claude/skills/graft/SKILL.md` were not read.
