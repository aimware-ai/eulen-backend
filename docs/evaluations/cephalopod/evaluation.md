# Cephalopod evaluation: TencentDB-Agent-Memory, octop-memory, octop-browser

| Item | Value |
|---|---|
| Source 1 | https://github.com/TencentCloud/TencentDB-Agent-Memory, commit `e9a82935b52741e0c798c75326e90b7144eb4d5f` (2026-10-15, branch `feat/server_team`); latest release in `CHANGELOG.md:10` is 2.0.3-beta.1 (2026-10-13); 1,258 tracked files, 437,103 lines |
| Source 2 | https://github.com/TencentCloud/octop-memory, commit `08233c0f89c02336c48d9d986be8b4728c8e6cc7` (2026-10-09, `main`); package 1.0.1; 273 tracked files, 76,358 lines |
| Source 3 | https://github.com/TencentCloud/octop-browser, commit `b3910fc50c964fabcc8a8cde6ccec7367dbb27dd` (2026-10-08, `main`); package 1.0.0; 99 tracked files, 20,869 lines |
| Source licences | MIT in all three (`LICENSE` of each). MIT is not among the restricted licences in `EULEN_BACKEND_ARCHITECTURE.md` §28 (`:2441-2457`) |
| Our commit | `origin/main` `6e97525fdd88f49730d69082d7fad23a363eec60` (worktree `research/cephalopod`, created from it after `git fetch origin`) |
| Evaluated | 2026-10-16 |
| Runtime used for every measurement of our code | Python 3.13.9 (`.python-version` 3.13; `requires-python >=3.13,<3.14`), Windows 11 Pro 10.0.26300, the project `.venv` (`tiktoken` 0.14.0), our modules imported from the worktree |
| Source environments | octop-browser 1.0.0: Python 3.13.9 virtual environment, `pydantic` 2.14.1, `websockets` 17.2, `aiohttp` 3.14.5, `mcp` 2.3.0, `pytest` 9.1.1. octop-memory 1.0.1: Python 3.13.9 virtual environment from its `uv.lock` dev group, `pytest` 9.0.3, `click` 8.4.1, `langgraph` 1.2.1, `psycopg` 3.3.4. Tencent Python SDK: Python 3.13.9 with `httpx`. Tencent Node services: not run (see Unverified in section 3) |
| Spend and network | No inference, embedding or other billed request was made. Every measurement of our code used recorded evidence in the repository or local execution. Sources were cloned over HTTPS |
| Prior records | `docs/evaluations/memory/MEMORY_EVAL_TENCENTDB_AGENT_MEMORY.md` (2026-08-18, Tencent release 2.0.0 to 2.0.1-beta.2), `EULEN_MEMORY_ARCHITECTURE.md` §2, `EULEN_BACKEND_ARCHITECTURE.md:1134`; `origin/research/scrapling:scrapling/evaluation.md` (rung-3 findings F3 to F5) |

Source permalink bases used below:
`https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/e9a82935b52741e0c798c75326e90b7144eb4d5f/`,
`https://github.com/TencentCloud/octop-memory/blob/08233c0f89c02336c48d9d986be8b4728c8e6cc7/`,
`https://github.com/TencentCloud/octop-browser/blob/b3910fc50c964fabcc8a8cde6ccec7367dbb27dd/`.

Adoption types used: **idea, written natively** (the idea is stated and realised in our codebase in our conventions; no source code or package enters); **package as is**; **deep engineering**. Both findings are ideas written natively. No finding is a package adoption and none is deep engineering.

---

## 1. Findings

Two findings. Each was proven by executed output against our code at the commit above.

### F1. Cache token counts per message

- **Useful and where in the source.** `MemoryCore/src/offload/context-token-tracker.ts:89-103` keeps a per-message token-count cache (`msgTokenCache`, a `WeakMap` keyed by message object and by the `_offloaded` flag; `cachedMessageTokens` recomputes only when the entry is absent or the flag changed); `:109-111` (`invalidateTokenCache`) drops an entry when a message is mutated in place; `:119-120` and `:135-138` state and apply it when summing a context snapshot, so unchanged messages reuse earlier counts.
- **Why.** Our history is append-only: turn k+1's history is turn k's with two messages added (`eulen/inference/context.py:35-37`). `count_text` (`eulen/inference/tokens.py:181-194`) tokenises every string on every call. Inside `assemble` each history message was counted twice when this was written (`_fit_history`, `context.py:683`, and the final `_tokens(assembled)`, `context.py:580` and `:707-708`); the recount has since been removed, leaving one count per message in a turn and the cross-turn re-count described next (see the multiplicity correction under Proof). `assemble` is called synchronously inside the async turn (`eulen/chat/turn.py:868`, `:952`); no `asyncio.to_thread` appears in `eulen/chat/`. The cost therefore grows with thread length on the single event loop that also carries the process's other in-flight turns; the capacity simulation recorded the two interactive workers at 96-98% CPU holding about 130-160 turns in flight (`eval/launch/capacity_sim/REPORT.md:14,407`). The same function counts a replayed history again wherever a request is bounded: `request_bound` (`eulen/inference/metered.py:168-181`) is reached through `_may_absorb` for every structured call (`metered.py:371-375,471`), including the memory judge, whose request replays the thread path (`eulen/chat/jobs.py:191-197`), and through `_hold_step` for every call of a stepped action (`metered.py:350-353`).
- **How.** Proposed: memoise `count_text` per distinct string (keyed by a digest of the text), so a message counted in an earlier turn, or earlier in the same turn, is not tokenised again; the function is pure, so every estimate would be unchanged. **Corrected 2026-10-23:** no such cache exists — at our commit or now, the only memoisation is `_encoding`'s process-lifetime encoder (`tokens.py:135-143`), and `count_text` tokenises every string on every call. What this repository actually changed is the second half of the problem, the duplicate count inside a single `assemble` (see the multiplicity correction under Proof). The cross-turn re-count this finding is about is still unbuilt, so the adoption stands as proposed rather than realised.
- **Proof (executed, target).**
  - Cost of one `assemble` call (budget 256,000; profile, 20 remembered facts, grounding block rendered with the stated passage count; median of 5 calls after warm-up): 6 messages and 8 passages, 6,922 tokens, 65 ms (English) and 12,263 tokens, 48 ms (Arabic); 40 messages and 12 passages, 30,371 tokens, 269 ms and 55,462 tokens, 197 ms; 150 messages and 12 passages, 102,751 tokens, 895 ms and 188,452 tokens, 593 ms.
  - Multiplicity: with `count_text` instrumented, one `assemble` over a 40-message history called it exactly twice for each of the 40 history messages (`{2: 40}`). **Corrected 2026-10-23:** the duplicate was `assemble`'s final full recount (`_tokens(assembled)`) over a context `_fit_history` had already priced, and it has been removed — `assemble` now reports the cost it accrued while fitting rather than re-summing the result. Re-measured by the same method: one `assemble` over a 40-message history calls `count_text` exactly once per history message (`{1: 40}`, 84 calls in total including region A, the turn and the framing). The cross-turn re-count this finding is about — every turn re-prices the whole history, because `assemble` is called afresh each turn — is unaffected, as are the series A and B timings above, which are the 2026-10-16 measurement and are not re-stated here.
  - Thread simulation, 60 turns per language. Each turn appends one user message and one assistant message of about 1,600 characters to the history; 20 remembered facts, 8 passages, budget 256,000. English ended at 44,933 tokens, Arabic at 65,340. Series A times `assemble` alone (the interactive turn). Per-turn time at turns 2, 16, 31 and 60 for no cache, cache kept across turns, cache cleared every turn: English 36 / 10 / 15 ms, 103 / 10 / 49 ms, 178 / 10 / 89 ms, 319 / 11 / 160 ms; Arabic 23 / 8 / 10 ms, 77 / 6 / 32 ms, 121 / 9 / 59 ms, 231 / 10 / 105 ms. Totals over 60 turns: English 12.9 s uncached, 0.7 s cached across turns (19.8x), 5.3 s cleared every turn (2.5x); Arabic 7.2 s, 0.5 s (13.3x), 3.5 s (2.1x). Series B times `assemble` plus one `count_messages` over the serialised payload (a third full count, as `request_bound` makes for a request that replays the history): English 15.4 s, 0.7 s (23.2x), 5.2 s (3.0x), turn 60 at 473 / 12 / 178 ms; Arabic 10.6 s, 0.5 s (20.9x), 3.6 s (3.0x), turn 60 at 331 / 10 / 127 ms. The 360 per-turn token estimates of series A (60 turns, 2 languages, 3 modes) were identical between the uncached and cached runs, as were those of series B.
  - Reproduction inputs: our `eulen.inference.context.assemble`, `eulen.inference.tokens.count_text` and `count_messages`, `eulen.inference.wire.Message`; no database, no provider.
- **References.** `eulen/inference/tokens.py:181-229`; `eulen/inference/context.py:27-37,580,673-694,707-708`; `eulen/inference/metered.py:168-181,335-337,350-353,371-375,471`; `eulen/chat/turn.py:855-880,940-955`; `eulen/chat/jobs.py:191-197`; `eulen/agent/council.py:131,163`; `eulen/agent/tasks.py:749,850`; `eulen/agent/deep_research.py:226`.
- **Exact target point.** `eulen/inference/tokens.py:181-194` (`count_text`), consumed through `count_message` (`:197-214`) and `count_messages` (`:227-229`) by `context.py:683` and `:708` and `metered.py:175`.
- **Adoption type.** Idea, written natively.

### F2. Mask credential-bearing query-string values of URLs in logs and Sentry events

- **Useful and where in the source.** `src/octop_browser/record/privacy.py:11-24` defines `SENSITIVE_RE` and `URL_KEYS` (`token`, `access_token`, `refresh_token`, `code`, `state`, `session`, `key`, `secret`, `password`, `auth`, `jwt`); `:27-40` (`redact_url`) parses the query, replaces the value of every listed key with `***`, keeps the rest of the URL, and returns the original string if parsing fails; `:61-81` (`redact_event`) applies it to every URL field of a recorded event.
- **Why.** `Redactor.text` (`eulen/observability/redaction.py:157-165`) applies four patterns (`:112-121`): bearer and basic credentials, JWTs, Stripe `sk_`/`rk_`/`whsec_` keys, and userinfo credentials in connection strings. A query-string credential matches none of them. `uvicorn.access` is re-pointed at the redacting handler (`eulen/observability/logging.py:55,181-184`) and logs each request line with its query string; the Zotero and Mendeley OAuth callbacks are GET routes whose query carries `oauth_verifier` and `state`, and `code` and `state` (`eulen/workspace/reference_manager_router.py:118-123`, `:188`). Fetch logging carries full page URLs in `fetch_url` fields (`eulen/knowledge/external/fetch.py:321,442,793,798,954`). Sentry events pass through the same `Redactor` (`eulen/observability/sentry.py`, `before_send`). The only existing query-string rule is identity-based and covers two configured endpoints (`logging.py:41-54`, `browser_cdp_url` and `diagram_render_browser_url`).
- **How.** Realised by adding one free-text rule to the redactor that masks the value of listed parameter names (plus the AWS presigned-URL names `X-Amz-Signature` and `X-Amz-Credential`) inside any URL that appears in a message, argument or structured field, leaving host, path and other parameters intact.
- **Proof (executed, target).** `Redactor.text` over three strings returned the first two unchanged: an S3 presigned URL with `X-Amz-Credential=AKIAEXAMPLE%2F20261016%2Fus-east-1%2Fs3%2Faws4_request` and `X-Amz-Signature=0123456789abcdef0123456789abcdef`; and `https://example.org/a?access_token=ya29.a0AfH6SMBexampletoken1234567890&x=1`. The third, `https://example.org/a?api_key=sk_live_notmatching&x=1`, had its value replaced only because the value matches the Stripe `sk_` pattern. Through the production `JsonFormatter` (`logging.py:110-166`), a `LogRecord` shaped like `uvicorn.access`'s (client address, method, path, HTTP version, status 302) for `/v1/reference-managers/mendeley/callback?code=AbCdEf1234567890xyzQ&state=Zm9vYmFyYmF6` produced a JSON line whose `message` contains `code=AbCdEf1234567890xyzQ&state=Zm9vYmFyYmF6` verbatim; the same for `/v1/reference-managers/zotero/callback?oauth_verifier=0123456789abcdef&state=Zm9vYmFyYmF6`.
- **References.** `eulen/observability/redaction.py:1-33,53-68,112-121,139-205`; `eulen/observability/logging.py:36-56,88-108,110-166,169-184`; `eulen/observability/sentry.py:1-30`; `eulen/workspace/reference_manager_router.py:45-48,118-123,188`; `eulen/workspace/reference_manager/zotero.py:141,156-164`; `Procfile:53` (uvicorn started without `--no-access-log`); `EULEN_BACKEND_ARCHITECTURE.md:2050` (§21.1) and `:2272` (§25.1).
- **Exact target point.** `eulen/observability/redaction.py:112-121` (`_TEXT_PATTERNS`) and `:157-165` (`Redactor.text`); every sink reaches it through `Redactor.value`, `field` and `arguments` (`:167-205`).
- **Adoption type.** Idea, written natively.

---

## 2. Rejected

Each entry: what was dropped, where in the source, proof of rejection. Entries that conflict with a `[DECIDED]` item state the conflict. Rejection bases are executed output (X), a traced code path (T), or a recorded repository measurement (M). IDs: T = TencentDB-Agent-Memory, O = octop-memory, B = octop-browser.

Measurement bases used by several entries:

- **Memory ranking harness (X).** The repository's memory gold set (`eval/memory/v1/`: 16 students, 30 facts each, 160 monolingual queries, 8 English and 8 Arabic students) with its recorded vectors (`evidence/vectors-Qwen--Qwen3-Embedding-0.6B--plain.jsonl.gz`) and recorded Postgres lexemes (`evidence/lexemes.json`). The decided ranking was re-implemented from `eulen/memory/service.py:133-160,236-295,527-582` and `eulen/knowledge/evaluation/memory.py:435-500`; it reproduces the decision record `eval/launch/memory_parameters.json` (`production` block) exactly: hybrid at 30 facts nDCG 0.724 (English) and 0.7221 (Arabic), recall 1.0 and 0.994; hybrid at 200 facts 0.6876 and 0.6893, recall 0.9654 and 0.9664; without a query vector 0.6924 and 0.7065 at 30, 0.6107 and 0.636 at 200. Metric: nDCG@26 over the selection (6 standing facts plus top 20), stores grown to 30 and 200 facts as the gate does. Differences are paired by query, 2,000 bootstrap resamples, 95% interval.
- **Judge-cost record (M).** `eval/launch/aux_overhead.json`: 40 measured turns; `memory_lifecycle` 40 calls, USD 0.0083638800, mean input 696 and output 930 tokens; `chat` USD 0.0141315000; rates per million tokens: input 0.06, cached input 0.015, output 0.18.
- **Extraction record (M).** `eval/memory/v1/extraction.jsonl` (144 cases: 72 expecting add, update or delete and 72 expecting noop) and `eval/memory/v1/evidence/extraction-*.jsonl` (2,064 recorded judge calls across seven instruction arms; the decided arm is `P1e-ranked`, `eval/launch/memory_parameters.json` `decisions.extraction.outcome`).

### R-T1. Adopt TencentDB-Agent-Memory (service, SDK or plugins) as a dependency
- **Source.** `MemoryCore/` (gateway, pipeline), `sdk/memory-core/python/`, `MemoryCore/openclaw-plugin/`, `MemoryProxy/`, `MemoryKnowledge/`, `MemoryPanel/`.
- **Proof (T, X).** `MemoryCore/package.json`: version 1.0.2-beta.1, `engines.node >=22.16.0`, dependency `sqlite-vec` 0.1.7-alpha.2, peers `node-llama-cpp` and `openclaw`. `git ls-files` shows no test files: the eight tracked paths containing `test` or `spec` are five `vitest` configurations and three scripts (`cleanup-vdb-test-dbs.ts`, `smoke-test.sh`, `p1-api-test.sh`). `README.md` effectiveness claims (`:275` PersonaMem 48% to 76%) have no benchmark code or data in the repository (the string `PersonaMem` occurs only in `README.md` and `README_CN.md`). The Python SDK imported on Python 3.13.9 (exports `AsyncMemoryClient`, `MemoryClient`, `TDAMError`, `ParamError`, `cos`, `errors`, `v2`) and requires `httpx`.
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:1134` (§11.1, `[DECIDED]`: TencentDB-Agent-Memory "explicitly not adopted as dependencies... That decision is not revisited") and `EULEN_MEMORY_ARCHITECTURE.md:45-62` (§2).

### R-T2. L2 scene blocks and L3 persona documents (the upper layers of the L0 to L3 pyramid)
- **Source.** `MemoryCore/src/core/prompts/scene-extraction.ts`, `persona-generation.ts`; `core/scene/*`; `core/persona/*` (`persona-generator.ts:261-270` writes the whole persona document).
- **Proof (T).** Scene blocks are markdown files written by an LLM with file tools (`scene-extractor.ts` header); the persona is one overwritten document. Our panel is per-fact read, edit and delete against `user_memories` (`eulen/memory/router.py:151-306`).
- **Conflict.** `EULEN_MEMORY_ARCHITECTURE.md:24-28` and `:45-62` (`[DECIDED]`: structured facts primary; coarser whole-document layers are "a worse fit for the editable-panel requirement"); `EULEN_UX_BLUEPRINT.md` §6.6 (entries "editable and deletable individually").

### R-T3. Hybrid recall by reciprocal rank fusion (k = 60)
- **Source.** `MemoryCore/src/core/hooks/auto-recall.ts:647-657` (`searchHybrid`); `core/store/search-utils.ts:18-52` (`RRF_K`, `rrfMerge`).
- **Proof (X).** Memory ranking harness, replacing the decided weighted sum with reciprocal rank fusion of the keyword-rank list and the vector-rank list: nDCG change against the decided ranking -0.0050 [-0.0078, -0.0026] at 30 facts and -0.0165 [-0.0241, -0.0095] at 200. Adding the recency list as a third fused list: -0.0088 [-0.0112, -0.0065] and -0.0262 [-0.0335, -0.0192]. Topical recall at 200 facts: 0.8542 (two lists) and 0.8260 (three lists) against 0.8938.
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md` §11.5 weights, decided by B6 (`eval/launch/memory_parameters.json` `decisions.ranking`: 0.45 keyword, 0.45 vector, 0.10 recency, half-life 120 days).

### R-T4. Absolute relevance floor on recalled memories
- **Source.** `MemoryCore/src/core/hooks/auto-recall.ts:459-460` (`maxResults` 5, `scoreThreshold` 0.3).
- **Proof (X).** Memory ranking harness, dropping any ranked fact whose decided score is below a floor: floor 0.15 changes nDCG by -0.0007 [-0.0020, 0.0000] at 30 facts and 0.0000 at 200 (selection unchanged); floor 0.25 by -0.0335 [-0.0446, -0.0226] and -0.0173 [-0.0254, -0.0097]; floor 0.35 by -0.0999 [-0.1153, -0.0831] and -0.0676 [-0.0808, -0.0537]. Topical recall at floor 0.25: 0.8531 at 30 facts and 0.8125 at 200, against 0.9917 and 0.8938.

### R-T5. Two-stage extraction: extraction without stored facts, then a batch conflict-detection call
- **Source.** `MemoryCore/src/core/prompts/l1-extraction.ts:15-101`, `l1-dedup.ts:16-70,163-236`; `core/record/l1-dedup.ts:1-110` (candidate recall `conflictRecallTopK` default 5).
- **Proof (M, T).** Two model calls per extraction batch against one call per turn in `eulen/chat/jobs.py:191-213`. The decided single-call judge shows ten comparison facts and reaches the stored fact in 1.0 of cases at 30 and 200 facts (`memory_parameters.json` `production.comparison`). In the decided arm `P1e-ranked`, the 24 restatement cases (16 `noop_known`, 8 `profile_restatement`; 72 recorded calls, three per case) were answered noop in all 72 calls, so no duplicate was added.

### R-T6. Batched extraction trigger (every N conversations with warm-up, or after idle)
- **Source.** `MemoryCore/src/utils/pipeline-manager.ts:1-90` (L1 fires when the conversation count reaches `everyNConversations`, thresholds 1, 2, 4, 8, then N, or after `l1IdleTimeoutSeconds`); `MemoryCore/src/config.ts:681-683` (defaults 5, warm-up on, 600 s).
- **Proof (M, T).** The judge is the largest auxiliary cost: `memory_lifecycle` USD 0.000209 per measured turn against USD 0.000353 for the chat call (59.2%); `w_aux` share 1.2017 of 2.7273 measured. It is enqueued after every answered turn (`eulen/chat/conductor.py:1210-1213`; `chat/jobs.py:99-244`) and is claimed per message (`lifecycle.claim`, `lifecycle.py:285-303`). A batched trigger was not measured: it requires inference calls, which were not made.
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:1165-1176` (§11.3, `[DECIDED]`: the judge runs "after a turn completes", is idempotent per `source_turn_id`, and compares each statement against the facts that apply in the context it was written under) and `EULEN_MEMORY_ARCHITECTURE.md:114-131` (§2.3, `[DECIDED]`); `lifecycle.stale_turn` (`:269-282`) is defined per message instant.

### R-T7. Content gate before extraction (and octop-memory's minimum-length capture gate)
- **Source.** Tencent `MemoryCore/src/utils/sanitize.ts:112-156` (`shouldCaptureL0`, `shouldExtractL1`: empty, framework noise, slash commands, symbol-only text; the length and injection filters are commented out at `:140-143,153`); octop-memory `src/octop_memory/application/runtime.py:388-396` with default `min_message_chars` 12 (`application/config.py:30`) and an explicit-intent override (`runtime.py:63-67`).
- **Proof (X).** Message lengths in the 144 extraction cases: positives (72) minimum 22, 5th percentile 36, median 67, maximum 132 characters; noops (72) minimum 15, median 43, maximum 107. A minimum-length gate skips, at 12 characters (octop default), 0 of 72 noop cases; at 20, 3 (4.2%) with 0 of 72 positives lost; at 30, 24 (33.3%) with 2 (2.8%) lost; at 40, 35 (48.6%) with 5 (6.9%) lost; at 50, 46 (63.9%) with 14 (19.4%) lost; at 60, 55 (76.4%) with 30 (41.7%) lost; at 80, 66 (91.7%) with 51 (70.8%) lost.

### R-T8. Context offload and tiered compaction of tool results (L1 summaries, Mermaid task canvas, mild, aggressive and emergency levels)
- **Source.** `MemoryCore/src/offload/*`, `offload_server/*` (`compact/compressor.ts:115-135` levels at 0.5, 0.85, 0.95 of the window; `mildCompress` `:141`); `offload/local-llm/prompts/l1-prompt.ts` (an LLM call that summarises each tool-call pair).
- **Proof (T, M).** The mild level replaces earlier `tool_result` content in place, which rewrites messages already sent; our tool loop appends only (`eulen/agent/toolloop.py:15-17,210-246`). The repository measured the cost of a changed prefix: grounded turns cached 9.6% of input against 34.6% when volatile content precedes stable content, over 766 settled turns (`eulen/inference/context.py:43-47`, `eval/economics/REPORT.md`); cached input costs USD 0.015 per million against 0.06 uncached (`aux_overhead.json` `rates_per_million`). Summarising each tool pair adds an inference call per tool result. The saving was not measured: it requires inference calls, which were not made.

### R-T9. BPE-free token estimator with per-script coefficients
- **Source.** `MemoryCore/src/offload/fast-token-estimate.ts:92-292` (Arabic coefficient 0.82 tokens per character at `:226-233`, Latin word-length buckets at `:119-166`).
- **Proof (X).** The estimator's rules were run against `count_text` on three corpora: English memory facts and queries, each text repeated 40 times (779,039 characters), +2.8%; the English architecture document (400,000 characters) +0.3%; Arabic memory facts and queries, repeated the same way (577,719 characters), +99.6% (406,863 against 203,864 tokens). Per item (336 each): English median +0.0%, 5th to 95th percentile -20.0% to +10.0%; Arabic median +92.6%, +50.0% to +150.0%.
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:2124-2126` (§22.1, `[DECIDED]`: English and Arabic are equal) and `eulen/inference/tokens.py:125-155` (the Arabic correction measured against the live route).

### R-T10. Provider-reported token baseline plus an estimated delta
- **Source.** `MemoryCore/src/offload/context-token-tracker.ts:3-5,122-166` (prefers API-reported `input_tokens`, supplements with tokenisation of deltas).
- **Proof (X).** 652 consecutive-turn pairs in `eval/thinking/runs/{primary,holdout,layout-ab}.jsonl` (three-turn threads, recorded `generation_input_tokens` plus `generation_cached_input_tokens`, recorded `estimated_input_tokens`). Predicting turn t as the provider count of turn t-1 plus the previous answer, the new question and message framing: within 10% of the provider count for 43.4% of pairs (grounded 27.4%, ungrounded 53.9%); the recorded estimate: 78.8% (grounded 73.7%, ungrounded 82.2%).

### R-T11. MemoryProxy: coding-agent LLM proxy (session init, injection, rate limit, memory as tools, cost-guard)
- **Source.** `MemoryProxy/src/**` (268 files); `rate-limit/guard.ts:29-130`; `README.md:1-140`; `guard-adapter.ts:1-18`.
- **Proof (T).** The proxy forwards OpenAI and Anthropic requests of coding-agent clients (`README.md`); Eulen is the model gateway itself. The rate guard throws `RateLimitExceededError` and answers 429 with `retry-after` when an instance's tokens-per-minute or requests-per-minute limit is reached (`guard.ts:29-90`). The cost and effort routing is a private extension package that the repository does not contain: `guard-adapter.ts:1-18` documents a passthrough fallback: "If the private extension package is not available". Memory is delivered to the model as read-only tools (`README.md` "L0/L1 are exposed as read-only tools"); our ordinary chat has no wire tool-calling (`eulen/agent/toolloop.py:21-29`).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:2003-2005` (§20.1, `[DECIDED]`: load beyond capacity is "absorbed by a queueing mechanism, never a hard failure"; `eulen/inference/admission.py:1-60`); `eulen/chat/schemas.py` `TurnRequest` (the reasoning dial is a stored preference, §9.5, with no per-turn override); `EULEN_MEMORY_ARCHITECTURE.md:144-152` (§2.5, `[DECIDED]`: bounded, ranked, never bulk-included per-turn selection).

### R-T12. MemoryPanel: team, agent and asset administration console
- **Source.** `MemoryPanel/src/**`, `MemoryPanel/web/**` (94 pages), `README.md:1-150`.
- **Proof (T).** The routes administer teams, agents, tasks, skills, wiki and code-graph assets with owner, visibility and ACL management; Chat Memory is administered as a team and agent asset with ownership and sharing (`domain/chat-memory-governance.ts` header, `routes/chat-memory.ts` header). Our panel is `eulen/memory/router.py`.

### R-T13. MemoryKnowledge: LLM-built wiki and code graph
- **Source.** `MemoryKnowledge/src/engines/wiki/**` (LLM ingest to markdown pages with a link graph), `engines/code/**`, `source-fetcher/**`, `README.md:1-60`.
- **Proof (T).** Inputs are documents and git repositories of an engineering team; ingestion is an LLM call per source chunk (`ingest-v2/index.ts`, `chunker.ts`). No retrieval-quality measurement exists in the source, and none was made here because it requires inference calls.

### R-T14. LLM-authored skills extracted from conversations
- **Source.** `MemoryCore/src/core/skill/**`; `MemoryProxy/src/skill/**` (injected `<available_skills>` and `<skill_tools>` blocks).
- **Proof (T).** Skills are produced by a review agent with write tools and injected into the system prompt. Ours are student-authored named bundles invoked per turn and folded into the turn as if typed (`eulen/agent/skills.py:1-40`).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:1440` (§15.2, `[DECIDED]`: structurally capped privilege) and §32.50.

### R-T15. Query-prompt-injection pattern list
- **Source.** `MemoryCore/src/utils/sanitize.ts:180-221` (`looksLikePromptInjection`).
- **Proof (T).** The only call to the predicate is commented out (`sanitize.ts:153`). Our write path admits only `user`-role messages (`eulen/memory/lifecycle.py:247-266`); the 8 `poisoning` cases (24 recorded calls) were answered noop in all 24 calls in the decided arm `P1e-ranked`.

### R-T16. Neutralising boundary markers in injected text
- **Source.** `MemoryCore/src/utils/sanitize.ts:12-77` (strips injected memory tags from captured text) and `:277-294` (`escapeXmlTags`), used once at `core/persona/persona-generator.ts:261`.
- **Proof (T).** The technique of making delimiter strings inert in text placed between delimiters is implemented natively in `eulen/inference/wire.py:11-15` for attachment text and filenames; the source contributes no technique absent from the repository.

### R-T17. Embedding input truncation, sub-batching and vector sanitising
- **Source.** `MemoryCore/src/core/store/embedding.ts:42` (`maxInputChars` 5000), `:389-393,494-505` (batch size 256), `:158-175` (NaN and infinity cleaning, L2 normalisation).
- **Proof (T).** `InferenceClient.embed` (`eulen/inference/client.py:800-833`) sends the text unchanged and returns the provider's vectors; a failed call degrades to no vector (`eulen/chat/runtime.py:218-227`). The provider's behaviour on an input above the embedding model's limit was not observed (no credential used, no billed call made); no recorded evidence of it exists in the repository.

### R-T18. Bulk clear of all stored memory
- **Source.** `MemoryCore/src/gateway/chat-memory-handlers.ts:1-60` (`/v3/chat-memory/clear`: removes content, keeps the asset).
- **Proof (T).** `eulen/memory/router.py` exposes list, create, edit and delete of one fact (`:151-306`); no usage data on how often a student holds many facts exists in the repository.
- **Conflict.** `EULEN_UX_BLUEPRINT.md` §6.6 (founder decision: entries "editable and deletable individually"); adding a bulk operation is a product decision.

### R-O1. Adopt octop-memory as a library
- **Source.** The package (`pyproject.toml`: Python >=3.12, zero core dependencies, MIT).
- **Proof (T).** Facts live in its own SQLite or PostgreSQL schema through a synchronous `Memory` API (`core.py`, `storage/backends/`); ours are rows of `user_memories` through SQLAlchemy and `asyncpg`.
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:1130-1134` (§11.1, `[DECIDED]`: built "directly on the committed Supabase Postgres instance... not a third-party memory framework").

### R-O2. Five-factor linear rerank
- **Source.** `src/octop_memory/pipeline/recall/rerank.py:40-58,111-175` (weights 0.40 rank-decay BM25, 0.20 importance, 0.15 confidence, 0.15 recency with a 30-day half-life, 0.10 layer prior).
- **Proof (X).** Memory ranking harness, with the factors our facts have (rank-decay of the keyword rank 0.40, 30-day recency 0.15, cosine 0.45; importance, confidence and layer constant): -0.0113 [-0.0138, -0.0088] at 30 facts and -0.0251 [-0.0320, -0.0184] at 200. Replacing only the keyword arm by BM25 over the store's lexemes, normalised to the best score (Tencent and octop FTS5 BM25), with the decided weights: -0.0037 [-0.0052, -0.0024] and -0.0145 [-0.0202, -0.0096]. octop-memory's own evaluation (`python -m evals.recall.run`, 13 synthetic queries, X3 in section 3) reports full pipeline P@5 0.737 against raw FTS 0.679 on its own fixtures; it was not used to rank the alternatives above.

### R-O3. Read-time near-duplicate suppression and per-entity diversification
- **Source.** `pipeline/recall/suppress.py:30-107` (Jaccard 0.85), `diversify.py:27-64` (3 per entity).
- **Proof (M, T).** Duplicates: no duplicate was added in the 24 restatement cases of the decided arm (72 calls, R-T5). Entities do not exist in `user_memories` (`eulen/memory/models.py:181-311`).

### R-O4. Candidate and promotion pipeline with review queue
- **Source.** `pipeline/extractor/*`, `pipeline/promotion/*` (value, evidence, entity, duplicate, conflict checks; statuses `needs_review`, `conflict`).
- **Proof (T).** A queue of candidates awaiting a user decision has no counterpart in the panel (`EULEN_UX_BLUEPRINT.md` §6.6).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:1165-1176` (§11.3, `[DECIDED]`: four actions add, update, delete, noop by one judge call).

### R-O5. Append-and-deprecate atom model
- **Source.** `types.py:183-212` (`superseded_by`, `deprecated_at`); `docs/agent/DECISIONS.md` ADR-005.
- **Proof (T).** Implemented natively: `MemoryStatus.SUPERSEDED` and `service.supersede` (`eulen/memory/models.py:105-110`, `service.py:739-750`).

### R-O6. Entity pages and headlines
- **Source.** `pipeline/page/*`, `types.py:266-320`.
- **Proof (T).** LLM-regenerated per-entity markdown with a protected user-notes section; the unit our panel edits is a fact.
- **Conflict.** `EULEN_MEMORY_ARCHITECTURE.md:24-28` (R-T2).

### R-O7. Episodes and daily, weekly, monthly digests
- **Source.** `pipeline/episode/*`, `types.py:341-440` (emotion label and intensity per event).
- **Proof (M, T).** The decided judge treats passing details and transient content as non-facts (`eulen/memory/lifecycle.py:101-107`); the instruction was right on 91% of held-out cases (`lifecycle.py:147-156`), and the 24 `noop_question` and `noop_passing` cases (72 recorded calls) were answered noop in every call of the decided arm. No measurement of value for students exists in the source.

### R-O8. Negation and qualifier preservation checks
- **Source.** `pipeline/extractor/prompts.py:42-68` (`NEGATION_TOKENS`), `:394-403` (anti-dilution rules).
- **Proof (X).** Over the 166 add and update outputs recorded for the decided arm `P1e-ranked`, 14 came from messages that carry a negation token (English: `not`, `no`, `never`, `don't`, `doesn't`, `won't`, `can't`, `cannot`, `isn't`, `aren't`, `without`, `stop`, `avoid`, `nor`, any `n't`; Arabic: `لا`, `لم`, `لن`, `ليس`, `ليست`, `غير`, `بدون`, `دون`, `بلا`); 13 outputs kept a negation token, and the one that did not (`en-p06-e7`: "It wasn't worth it anymore" stored as "Closed their small Instagram shop selling handmade candles last week.") dropped a subjective remark, not a factual qualifier. Across all seven arms: 49 of 705 outputs carry a negation token in the message, 5 lack one.

### R-O9. Minimum message length for capture, with explicit "remember this" override
- **Source.** `application/runtime.py:63-67,388-396,897-898`; `application/config.py:30`.
- **Proof (X).** See R-T7: default 12 characters skips 0 of 72 noop cases.

### R-O10. Latency budgets and deadlines on recall (and Tencent's recall timeout)
- **Source.** `pipeline/recall/timeout.py:53-123` (50 ms atom, 30 ms page, 30 ms raw, 200 ms total; `with_deadline` runs a stage in a worker thread), `recall/__init__.py:420-449`; Tencent `core/hooks/auto-recall.ts:104-133` (5,000 ms race).
- **Proof (M).** Measured retrieval step: p50 6.475 ms and p95 9.194 ms at the 200-fact ceiling, p95 30.172 ms at 800 facts, against the 50 ms budget (`eval/launch/memory_parameters.json` `decisions.ceiling.measured`; raw rows in `eval/memory/v1/evidence/latency.json`). Both sources enforce the deadline on a thread or timer; the gain is unmeasurable on a step that finishes in under 10 ms.

### R-O11. Short-lived recall result cache
- **Source.** `pipeline/recall/cache.py:1-100` (key thread and query hash, 60 s).
- **Proof (M).** Same measurement as R-O10: the step cached takes under 10 ms at p95.

### R-O12. Query parser with time and co-reference hints, active-entity stack
- **Source.** `pipeline/recall/parser.py:1-80`, `router.py:1-60`, `thread_state.py:1-148`.
- **Proof (X, T).** The parser recognises English and Chinese expressions only. Of the 160 monolingual queries in the gold set, 6 match an English or Arabic time-reference pattern (`yesterday`, `last week`, `last month`, `last time`, `earlier`, `ago`, `previously`, `before`, `the other day`; `أمس`, `الأسبوع الماضي`, `الشهر الماضي`, `المرة الماضية`, `قبل`, `سابق`, `منذ`); all six are uses of "before" a test, exam, deadline or event (five English, one Arabic: `ar-p06-q07`); none asks for a time-bounded memory. Entities do not exist in our model.

### R-O13. Offline semantic consolidation of duplicate facts
- **Source.** `pipeline/lifecycle/consolidate.py:1-170` (Jaccard prefilter 0.6, LLM confirmation, union-find, keeper by importance).
- **Proof (M).** No duplicate fact was added in the 24 restatement cases (72 calls, R-T5); in the 16 `add_general` cases (48 calls) the decided arm answered add 39 times and noop 9 times, and no call added a fact that was already stored.

### R-O14. Portable export packages and JSONL migration
- **Source.** `operations/migration/*`, `.hmpkg` packer and adopter.
- **Proof (T).** The account export already includes `user_memories` with superseded rows (`eulen/analytics/account_export.py:14,231,301-302`).

### R-O15. Garbage collection, vacuum and LangGraph checkpoint pruning
- **Source.** `pipeline/lifecycle/gc.py`, `vacuum.py`, `checkpoint_gc.py`, `storage/backends/sqlite_checkpoint*.py`.
- **Proof (T).** SQLite file maintenance and LangGraph checkpoint tables; our store is managed Postgres and the project has no LangGraph dependency (`pyproject.toml`).

### R-O16. Stripping `<think>` blocks from captured content
- **Source.** `application/runtime.py:936-` (`_strip_think_tags`).
- **Proof (X).** 0 of 1,091 recorded answers in `eval/thinking/runs/*.jsonl` contain `<think`; the served model returns reasoning in a separate field (`eulen/inference/tokens.py:58-83`).

### R-O17. Secret-pattern masking of captured content
- **Source.** `application/runtime.py:69-72,998` (`SECRET_PATTERNS`).
- **Proof (T).** The captured unit is the student's stored message, which is never rewritten (`eulen/chat/compaction.py:19-36`; `EULEN_BACKEND_ARCHITECTURE.md` §4.6, messages retained as written).

### R-O18. Vector index adapters and embedding providers (Chroma, Qdrant, sentence-transformers, stdlib HTTP)
- **Source.** `storage/vector/*`.
- **Conflict.** `EULEN_MEMORY_ARCHITECTURE.md:95-101` (§2.1, `[DECIDED]`: pgvector on the committed Supabase Postgres).

### R-O19. Command line, dashboard, JSON-RPC bridge, Hermes and OpenClaw plugins
- **Source.** `adapters/*`, `plugins/*`.
- **Proof (T).** Host integration for the Hermes and OpenClaw agents; no consumer exists in our repository.

### R-O20. LLM client port and mock
- **Source.** `ports/llm/*`.
- **Proof (T).** Our inference path is `openai` plus `instructor` over `eulen/inference/client.py` and `structured.py` (`pyproject.toml:50-56`).

### R-O21. CJK-aware text normalisation for full-text indexing
- **Source.** `storage/backends/fts_text.py:1-91`.
- **Proof (T).** Han-specific; our keyword arm lexes English and Arabic with Postgres dictionaries (`eulen/memory/service.py:236-259`).

### R-B1. Adopt octop-browser as a dependency or tool
- **Source.** The package (`pyproject.toml`: dependencies `websockets`, `pydantic`, `aiohttp`, `mcp>=1.9,<3`).
- **Proof (X, T).** On Python 3.13.9 the unit suite gave 215 passed, 9 skipped, 24 failed; 10 of the 24 fail with `'Server' object has no attribute 'list_tools'` at `mcp_server.py:367` and a further one asserts an `mcp` version below 2 against the resolved 2.3.0, which the `<3` range in `pyproject.toml` allows while its own comment says the `<2` ceiling "is required" (X1 in section 3). Rung 3 is dormant by default (`browser_cdp_url` defaults to `None`, `config/base.py:1177`).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:2909-2910` (§32.43, `[DECIDED]`: "no LLM-driven browsing"; `eulen/knowledge/external/fetch.py:52-55`).

### R-B2. Direct CDP client in place of the Playwright client at rung 3
- **Source.** `src/octop_browser/cdp/client.py:30-177`.
- **Proof (T, X).** A search of octop-browser's `src` for `Fetch.`, `requestPaused` and `setRequestInterception` finds nothing; rung 3's per-request guard needs interception (`BrowserRequestGuard`, `eulen/knowledge/external/fetch.py:268-355`, driven by Playwright `route` and `request` events). `playwright` also remains required for the diagram browser (`deploy/diagram-browser/Dockerfile`: `playwright run-server`; `pyproject.toml:130`), so no dependency is removed.

### R-B3. Tiered DOM output with element references
- **Source.** `dom/builder.py:137-399`, `dom/refs.py`.
- **Proof (T).** Output is a list of interactive elements with references for an agent to act on; rung 3 returns page HTML for extraction (`fetch.py:401-436`).

### R-B4. Record and replay of browsing sessions, semantic collapse, skill generator
- **Source.** `record/*` (outlined: `recorder.py`, `semantic.py`, `replay.py`, `skill_generator.py`, `daemon.py`).
- **Proof (T).** Replay is skill-guided agentic execution (`README.md`, "Record & replay").
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:2909-2910` (§32.43); `EULEN_BACKEND_ARCHITECTURE.md:1440` (§15.2).

### R-B5. Persistent profiles and login persistence
- **Source.** `profile.py`, `cdp/launcher.py`, `README.md` "Auth persistence".
- **Proof (T).** `fetch.py:389-394` records the rule: the connection is opened per fetch and closed after, because a long-lived session "would share cookies and storage between two students' fetches, which is a cross-user leak in a cache §10.10 deliberately keeps content-scoped".

### R-B6. Idle reaper for local Chrome processes
- **Source.** `idle.py:22-151`.
- **Proof (T).** Eulen starts no local Chrome; both browsers are remote (`config/base.py:1177`, `:1726`).

### R-B7. Local Chromium provisioning
- **Source.** `cdp/launch_prep.py:1-251`, `install.py`, `linux_deps.py`, `playwright_download.py`, `cdp/launcher.py:190-231`.
- **Proof (T).** The diagram browser is a pinned image (`deploy/diagram-browser/Dockerfile`: `mcr.microsoft.com/playwright:v1.62.0-noble@sha256:baed2032...`); rung 3 launches no local browser (`fetch.py:23-25`).

### R-B8. MCP server, command line and stateless tool entry point
- **Source.** `mcp_server.py`, `cli.py`, `tool_interface.py:225-346`.
- **Proof (T).** The project has no `mcp` dependency (`pyproject.toml`); the same observation is recorded for another source in `origin/research/scrapling:scrapling/evaluation.md` (R9).

### R-B9. Navigation that waits for the `load` event with a bounded wait whose timeout is swallowed
- **Source.** `actions/navigate.py:25-57` (`Page.loadEventFired`, 5 s).
- **Proof (T).** The mechanism is the one recorded as F5 in `origin/research/scrapling:scrapling/evaluation.md` against `fetch.py:420-424`; it was not re-measured here. Rung 3 is dormant by default (`config/base.py:1177`).

### R-B10. Raised CDP frame-size cap for screenshots
- **Source.** `cdp/client.py:56-73`, `settings.py` (`BROWSER_USE_CDP_MAX_MESSAGE_SIZE`, 32 MiB).
- **Proof (T).** Neither of our browsers captures screenshots over a CDP socket we own: rung 3 reads page content through Playwright; diagrams are captured by Playwright's own client (`eulen/workspace/diagrams.py:838`).

### R-B11. Per-action metrics and hook events
- **Source.** `hooks.py:19-53`, `models.py:10-42`, `session.py:895-903`.
- **Proof (T).** Counters and callbacks around interactive actions; no counterpart operation exists in our fetch ladder, whose usage is metered by minutes (`fetch.py:749-774`, `eulen/accounts/pricing`).

---

## 3. Coverage ledger

The inventory is every file `git ls-files` lists at the three source commits: 1,630 files (TencentDB-Agent-Memory 1,258; octop-memory 273; octop-browser 99). Each file belongs to exactly one row below; the rows were produced by rules applied to the inventory, and a file matching no rule stops the generation (none did: 1,258 + 273 + 99 matched). A unit is a file or a group of files treated alike; the file list of any group is `git ls-files` at the commit, filtered by the stated path rule.

Method codes:

- **R**: read in full, line by line.
- **P**: read in part; the ranges are stated in the note.
- **O**: outlined. For each file the leading documentation comment (and, for Python, the module docstring plus the name and first docstring line of every class and function) was extracted by script and read; bodies were not read.
- **C**: keyword census only. Every text file of the three sources was scanned by script with the 22 patterns listed below; only counts were produced and nothing was read.
- **D**: data, generated or binary content, inspected by type and size (and, where stated, directory structure).
- **X**: executed (tests, evaluations, imports); test bodies were not read.
- **N**: not examined beyond path and size.

Classifications mean: *applicable* (the unit bears on a subsystem of ours and was examined for a finding), *not applicable* (the unit serves a function our product does not have), or *conflicts `[DECIDED]`* (adopting it contradicts a recorded decision). Findings are F1 and F2; rejected units carry their R-ID.

### Units by repository


#### octop-browser

| Unit | Files | Lines | Classification | Method | Note |
|---|---:|---:|---|---|---|
| README_CN, AGENTS, CHANGELOG, CONTRIBUTING, SECURITY, Makefile, `.github`, `.githooks`, `.pre-commit-config.yaml`, `skills/`, `.cursor/`, `.codebuddy/`, `scripts/`, dotfiles | 25 | 2,695 | Documentation and repository tooling | C | Keyword census only; not read |
| LICENSE | 1 | 21 | Licence | P | MIT confirmed from the first lines |
| README.md | 1 | 397 | Documentation | R | Read in full |
| assets/images/banner.jpeg | 1 | 502 | Image | D | Size 130,681 bytes; not viewed |
| pyproject.toml | 1 | 86 | Package metadata | R | Read in full: `requires-python >=3.11`; dependencies `websockets`, `pydantic`, `aiohttp`, `mcp>=1.9,<3`; MIT |
| src/octop_browser core modules (`__init__`, models, hooks, mode, settings, idle, session, tool_interface) | 8 | 1,649 | Interactive browser-agent runtime; no counterpart in our stack | R | Read in full |
| empty package markers | 4 | 0 | Empty files | D | Size 0 bytes in the inventory |
| src/octop_browser actions (capture, interact), profile, install, linux_deps, playwright_download, cli, mcp_server | 8 | 2,961 | Local profile, installer, CLI and MCP plumbing; not applicable (R-B1, R-B5, R-B7, R-B8) | O | Every module, class and function outlined with the first docstring line; bodies unread |
| src/octop_browser CDP client, launch preparation, DOM builder and refs, navigate and eval actions | 6 | 1,002 | Interactive browser-agent runtime; no counterpart in our stack | R | Read in full; a search of `src` for `Fetch.`, `requestPaused` and `setRequestInterception` finds nothing |
| src/octop_browser/cdp/launcher.py | 1 | 712 | Local Chromium launch; not applicable (our browsers are hosted) | O+P | Definitions outlined; the Chromium flag block (lines 190-231) read; remainder unread |
| src/octop_browser/record recorder, semantic collapse, replay, skill generator, store, daemon, matcher, models, settings | 10 | 2,509 | Record and replay of browsing sessions; conflicts `[DECIDED]` (R-B4) | O | Every module, class and function outlined with the first docstring line; bodies unread |
| src/octop_browser/record/injected/recorder.js | 1 | 349 | Injected page recorder script; not applicable | N | Not read; keyword census only |
| src/octop_browser/record `privacy.py`, `url_filter.py` | 2 | 134 | `privacy.py` is the source of F2; `url_filter.py` holds site-specific filters (not applicable) | R | Read in full |
| tests/integration and package markers | 5 | 191 | Test suite requiring a real Chromium | N | Not executed; not read |
| tests/unit | 24 | 5,397 | Test suite | X | Executed on Python 3.13.9, Windows 11: 215 passed, 9 skipped, 24 failed (`asyncio.open_unix_connection` absent on Windows; `HOME` semantics on Windows; `os.geteuid`; `mcp` 2.3.0 resolved against code written for the `mcp` 1.x decorator API). Test bodies unread |
| uv.lock | 1 | 2,265 | Lock file | D | Size only |

#### octop-memory

| Unit | Files | Lines | Classification | Method | Note |
|---|---:|---:|---|---|---|
| README_CN, CHANGELOG, CONTRIBUTING, SECURITY, Makefile, other `docs/`, `examples/`, `scripts/`, `.github`, `.githooks`, `.cursor`, `.codebuddy`, dotfiles | 37 | 3,408 | Documentation and repository tooling | C | Keyword census only; not read |
| README.md, AGENTS.md | 2 | 313 | Documentation | R | Read in full |
| LICENSE | 1 | 21 | Licence | P | MIT confirmed from the first lines |
| assets/images | 1 | 737 | Image | D | Not viewed |
| docs/agent DECISIONS.md, KNOWN_RISKS.md | 2 | 187 | Design records | R | Read in full |
| evals/routing and package markers | 3 | 89 | Routing evaluation | N | README listed; not executed |
| evals/recall (fixtures, runner, golden dataset) | 3 | 454 | Synthetic recall evaluation | X | Executed: 13 synthetic queries; raw FTS P@5 0.679, MRR 0.833; full pipeline P@5 0.737, MRR 0.910 |
| plugins/hermes (Python) | 5 | 1,029 | Host plugin for the Hermes agent; not applicable | O | Every module outlined |
| plugins/openclaw (TypeScript) | 26 | 8,737 | Host plugin for the OpenClaw agent; not applicable | C | Line counts and keyword census only; not read |
| pyproject.toml | 1 | 166 | Package metadata | P | First 80 lines read: `requires-python >=3.12`; zero core dependencies; optional extras; MIT |
| src/octop_memory remaining Python modules (core, service, storage backends, vector adapters, pipelines: extractor, promotion, page, episode, lifecycle; ports; domain; adapters: bridge, cli, dashboard; operations/migration) | 95 | 28,710 | Memory engine internals, adapters and migration tooling; engine adoption conflicts `[DECIDED]` (R-O1) | O | Module docstring and definitions of every file outlined; bodies unread except where other rows say otherwise |
| src/octop_memory/adapters/dashboard/static/index.html | 1 | 892 | Dashboard page | N | Not read; keyword census only |
| src/octop_memory/application/config.py | 1 | 76 | Runtime policy defaults | P | Capture default `min_message_chars` (line 30) read; remainder unread |
| src/octop_memory/application/runtime.py | 1 | 1,063 | Capture filters, extraction trigger, secret patterns; rejected (R-O9, R-O16, R-O17) | P | Lines 40-120, 340-440 and 860-930 read; remainder outlined |
| src/octop_memory/pipeline/extractor/prompts.py | 1 | 454 | Candidate extractor prompt and negation tokens; measured and rejected (R-O8) | R | Read in full |
| src/octop_memory/pipeline/lifecycle/consolidate.py | 1 | 368 | Offline semantic dedup; rejected (R-O13) | P | Lines 1-170 read (algorithm and defaults); remainder unread |
| src/octop_memory/pipeline/recall `__init__`, rerank, suppress, diversify, budget, timeout | 6 | 1,335 | Recall pipeline; measured and rejected (R-O2, R-O3, R-O10) | R | Read in full |
| src/octop_memory/pipeline/recall `parser.py`, `router.py` | 2 | 391 | Query parsing (entity, time, coreference hints; English and Chinese only) and source routing; rejected (R-O12) | P | Parser lines 1-80 and router lines 1-60 read; remainder outlined |
| src/octop_memory/types.py | 1 | 568 | Data model (RawEvent, Candidate, AtomCard, Entity, EntityPage, Episode, Digest, Journal) | R | Read in full |
| tests | 82 | 23,422 | Test suite | X | Executed on Python 3.13.9, Windows 11: 1294 passed, 133 skipped (PostgreSQL cases), 3 failed (Windows path and home-directory semantics). Test bodies unread |
| uv.lock | 1 | 3,938 | Lock file | D | Size only |

#### TencentDB-Agent-Memory

| Unit | Files | Lines | Classification | Method | Note |
|---|---:|---:|---|---|---|
| INSTALL*, ROADMAP*, CONTRIBUTING*, per-component READMEs and docs, YAML and JSON configuration, Dockerfiles, env examples, `.github`, OpenAPI specs, SQL init, HTML benchmark viewers | 146 | 26,676 | Documentation and configuration | C | Keyword census only; not read |
| README.md, CHANGELOG.md, LICENSE | 3 | 857 | Documentation and licence | P | README lines 1-200, CHANGELOG lines 1-140, LICENSE first 12 lines read: MIT; latest release 2.0.3-beta.1 (2026-10-13) |
| MemoryCore/openclaw-plugin, pi-plugin, hermes-plugin (code) | 13 | 2,731 | Coding-agent host plugins; not applicable | O | Leading documentation comment of every file extracted and read |
| MemoryCore/package.json | 1 | 182 | Package metadata | R | Dependencies read: version 1.0.2-beta.1; `engines.node >=22.16.0`; `sqlite-vec` 0.1.7-alpha.2; peers `node-llama-cpp`, `openclaw` |
| MemoryCore/scripts (MongoDB L0 benchmarks, migration, Opik import, installers, vector-DB probes, e2e helpers) | 35 | 10,435 | Operator tooling and Tencent-store benchmarks; not applicable | O | Leading documentation comment of every code file extracted and read |
| MemoryCore/src remaining TypeScript (store backends SQLite/TCVDB/MongoDB, scene and persona, skill system, metadata and permissions, observability, quota, gateway routers, offload client/server/local-llm, adapters, task-source, utils, services) | 301 | 92,681 | Memory service internals, multi-tenant control plane, vendor stores, observability; adoption conflicts `[DECIDED]` (R-T1, R-T2, R-T8, R-T14) | O | Leading documentation comment of every file extracted and read; bodies unread except where other rows say otherwise |
| MemoryCore/src `auto-capture.ts`, `l1-extraction.ts`, `l1-dedup.ts` (prompt), `sanitize.ts`, `fast-token-estimate.ts`, `context-token-tracker.ts`, `search-utils.ts`, `tokenize.ts`, `api-sanitize.ts` | 9 | 2,202 | Capture and extraction prompts, text sanitising, token estimation, rank fusion, tokenising; `context-token-tracker.ts` is the source of F1; the others are measured or traced and rejected (R-T3, R-T5, R-T7, R-T9, R-T10) | R | Read in full |
| MemoryCore/src `core/store/embedding.ts`, `config.ts` | 2 | 1,548 | Embedding service; configuration schema | P | Lines selected by pattern read (truncation, batching, retry; pipeline trigger defaults at `config.ts` 95-103 and 681-685); remainder unread |
| MemoryCore/src `pipeline-manager.ts`, `l0-recorder.ts`, `record/l1-dedup.ts`, `gateway/error-handler.ts`, `offload_server/compact/compressor.ts` | 5 | 3,638 | Extraction scheduling, L0 recording, dedup orchestration, error mapping, tiered compaction | P | Leading 80-140 lines of each read (design comments, trigger rules, level thresholds); function list of `compressor.ts` extracted; remainder unread |
| MemoryCore/src/core/hooks/auto-recall.ts | 1 | 1,018 | Recall hook (strategies, RRF, threshold, timeout) | P | Lines 1-680 of 1018 read; remainder outlined |
| MemoryCore/src/gateway/generated | 2 | 4,161 | Generated code (Kubb) | D | File header states it is generated; not read |
| MemoryKnowledge/README.md | 1 | 129 | Documentation | P | Lines 1-60 read |
| MemoryKnowledge/src (wiki ingest engine, code-graph bridge, source fetchers, stores, routes, MCP server) | 92 | 15,946 | Wiki and code-graph service for engineering teams; not applicable (R-T13) | O | Leading documentation comment of every file extracted and read |
| MemoryPanel/README.md | 1 | 141 | Documentation | P | Lines 1-150 read |
| package-lock.json, pnpm-lock.yaml (MemoryCore, MemoryProxy, MemoryPanel, MemoryKnowledge) | 4 | 11,954 | Lock files | D | Size only |
| MemoryPanel/scripts | 7 | 1,128 | Operator tooling; not applicable | O | Leading documentation comment of every code file extracted and read |
| MemoryPanel/src (admin console backend: auth, routes, domain) | 67 | 11,407 | Team, agent and asset administration; not applicable (R-T12) | O | Leading documentation comment of every file extracted and read; route file list read |
| MemoryPanel/web (React admin UI) | 202 | 50,209 | Admin UI; not applicable (R-T12) | D | Directory structure counted (`src/pages` 94, `src/components` 35, `src/lib` 21, `src/services` 12, `src/layouts` 10); no file read |
| MemoryProxy/README.md | 1 | 345 | Documentation | P | Lines 1-140 read |
| MemoryProxy/scripts (QA smoke scripts, setup scripts) | 14 | 3,565 | Operator tooling; not applicable | O | Leading documentation comment of every code file extracted and read |
| MemoryProxy/src (request pipeline stages and runners, injection pipeline and agent profiles, session init, `mem:` commands, rate limit, storage, reporting) | 267 | 62,486 | LLM-request proxy for coding-agent clients; adoption conflicts `[DECIDED]` (R-T11) | O | Leading documentation comment of every file extracted and read; bodies unread except `guard.ts` |
| MemoryProxy/src/rate-limit/guard.ts | 1 | 138 | Per-instance TPM/QPM guard returning 429; conflicts `[DECIDED]` (R-T11) | R | Read in full |
| adapters/, agents/, deploy/ code and scripts (opencode adapter, per-client asset importers, global image start scripts) | 16 | 7,440 | Per-client setup and deployment tooling for Tencent services; not applicable | O | Leading documentation comment of every code file extracted and read |
| assets/images, assets/videos, screenshots, archives | 35 | 117,144 | Binary assets | D | Size and type only |
| sdk/memory-core/python (v2/v3 HTTP client) | 13 | 4,961 | Client for the Tencent service; adoption conflicts `[DECIDED]` (R-T1) | X+O | Installed on Python 3.13.9 and imported (exports `AsyncMemoryClient`, `MemoryClient`, errors, `cos`, `v2`); requires `httpx`; leading comment of every file read |
| sdk/memory-core/typescript | 19 | 3,981 | TypeScript client; not applicable (no Node runtime in our stack) | O | Leading documentation comment of every code file extracted |

#### Files by method

| Repository | R | P | O+P | O | X | X+O | C | D | N | Total |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| octop-browser | 18 | 1 | 1 | 18 | 24 | 0 | 25 | 6 | 6 | 99 |
| octop-memory | 12 | 7 | 0 | 100 | 85 | 0 | 63 | 2 | 4 | 273 |
| TencentDB-Agent-Memory | 11 | 14 | 0 | 831 | 0 | 13 | 146 | 243 | 0 | 1258 |

### Executed runs on the sources

| # | Run | Environment | Result |
|---|---|---|---|
| X1 | octop-browser `pytest tests/unit` after `pip install -e ".[dev]"` | Python 3.13.9, Windows 11; `mcp` 2.3.0, `websockets` 17.2, `aiohttp` 3.14.5 | 215 passed, 9 skipped, 24 failed. Causes seen in the tracebacks: `test_install.py` (11): 6 `'Server' object has no attribute 'list_tools'` (`mcp` 2.3.0, `mcp_server.py:367`) and 5 `os.geteuid` absent on Windows; `test_mcp_server.py` (5): 4 the same `list_tools` error and `test_mcp_version_is_within_supported_range` asserting a version below 2 against the resolved (2, 3, 0); `test_capture.py::test_user_home_is_expanded` (`HOME` does not set the home directory on Windows); `test_record_daemon_client.py::test_send_request_reports_missing_daemon` (`asyncio.open_unix_connection` absent on Windows); `test_launcher.py::test_build_flags_headless_includes_gpu_and_shm_flags` (`launcher.py:307`, `os.geteuid`); `test_linux_deps.py` (5): `os.geteuid` shown for `test_with_privileges_noop_when_root`, the other four not inspected |
| X2 | octop-memory `pytest tests -q` after `uv sync --group dev --python 3.13` | Python 3.13.9, Windows 11 | 1294 passed, 133 skipped (PostgreSQL cases, no server), 3 failed in 156.88 s: `test_bridge_host_files.py::TestScanOnce::test_unsafe_allowlist_patterns_are_ignored` (`NotImplementedError: Non-relative patterns are unsupported` from `pathlib.Path.glob`), `test_portable_sources.py::test_list_sources_discovers_agent_stores[.octop/agents]` and `[.octop-harness]` (home-directory discovery on Windows) |
| X3 | octop-memory `python -m evals.recall.run` | Python 3.13.9 | 13 synthetic queries seeded; raw FTS baseline overall P@5 0.679, MRR 0.833; full pipeline P@5 0.737, MRR 0.910 (+0.058 P@5); classes: coref 1 query (baseline P@5 0.000, pipeline 0.750), entity lookup 6 (0.806, 0.806), time-bounded 1 (1.000, 1.000), topical 5 (0.600, 0.600) |
| X4 | Tencent Python SDK `uv pip install sdk/memory-core/python`, then import | Python 3.13.9 | Imports; exports `AsyncMemoryClient`, `MemoryClient`, `ParamError`, `TDAMError`, `cos`, `errors`, `v2`; requires `httpx` |

### Measurements of our code (inputs and results)

| # | Measurement | Inputs | Result |
|---|---|---|---|
| M1 | Memory ranking harness: decided ranking and alternatives | `eval/memory/v1` personas and queries, recorded vectors and lexemes, `service.STANDING_LIMIT`, `MEMORY_TOP_K`, `eval/launch/memory_parameters.json` | Decided ranking reproduced exactly (R section header); alternatives in R-T3, R-T4, R-O2 |
| M2 | Negation preservation audit | `eval/memory/v1/extraction.jsonl`, `evidence/extraction-*.jsonl` (2,064 calls) | R-O8 |
| M3 | Judge action census by case kind in the decided arm | same | R-T5, R-T15, R-O3, R-O7, R-O13 |
| M4 | Message-length gate audit | `extraction.jsonl` (144 cases) | R-T7 |
| M5 | Time-reference query count | `eval/memory/v1/queries.jsonl` (160 monolingual queries) | R-O12 |
| M6 | Tencent-style estimator against `count_text` | memory gold texts, `EULEN_BACKEND_ARCHITECTURE.md` (first 400,000 characters) | R-T9 |
| M7 | Provider-anchored token baseline against the recorded estimate | `eval/thinking/runs/*.jsonl` (1,091 rows, 652 consecutive-turn pairs) | R-T10 |
| M8 | `assemble` cost, call multiplicity, 60-turn thread with and without a token-count cache | `eulen.inference.context`, `tokens`, `wire` | F1 |
| M9 | `Redactor` and `JsonFormatter` on URLs and an `uvicorn.access`-shaped record | `eulen.observability` | F2 |
| M10 | `<think` occurrence | `eval/thinking/runs/*.jsonl` (1,091 answers) | R-O16 |

The measurement scripts are scratch files outside the repository and are not committed. M1 to M7 read only files already in the repository. M1 to M5 and M7 do not depend on the machine; M6, M8 and M9 timing figures were measured on the machine named in the header.

### Unverified

- **Tencent Node services** (MemoryCore gateway, MemoryProxy, MemoryPanel, MemoryKnowledge): not installed or started. The repository ships no test files (R-T1). A time-boxed dependency install of `MemoryCore` was started in the background and left an empty log; no gateway start was attempted. Live behaviour of the gateway, its retrieval and its extraction paths is unverified.
- **Tencent README effectiveness claims** (`README.md:275`; the token-saving figure cited in `doc/MEMORY_EVAL_TENCENTDB_AGENT_MEMORY.md` §6): not reproduced; the repository holds no benchmark code or data for them.
- **Tencent private extension package** (`@context-proxy/cost-guard`, used by `MemoryProxy/src/guard-adapter.ts` and `request-prepare-adapter.ts`): absent from the repository.
- **octop-browser integration tests and any real Chromium behaviour**: not run.
- **octop-memory PostgreSQL backend** (133 skipped tests), **Chroma and Qdrant adapters** (its `README.md` states real-index integration is unverified), and **`evals/routing`**: not executed.
- **Provider behaviour on an embedding input above the model's limit** (R-T17): not observed; no billed call was made.
- **Effects of batched extraction and of context offload** (R-T6, R-T8): not measured; both need inference calls.
- **Windows failures** (X1, X2): causes taken from the tracebacks; not re-run on Linux.
- **Gold-set limits**: the memory gold set is authored and labelled by one hand (`eval/memory/README.md`); M1 to M5 inherit that limit.
- **Depth for outlined units**: bodies of the files marked O were not read; a technique living only in such a body, and not described by its header comment or definition names, is outside what this ledger covers.

### Keyword census (C)

Patterns, matched case-insensitively over every text file:

- arabic: `arabic|\bRTL\b|\bbidi\b|` plus any character in the range U+0600 to U+06FF
- multilingual-nonCJK: `\b(hindi|persian|farsi|urdu|turkish)\b`
- tokenize/tokens: `tiktoken|token.?count|estimateTokens|count_tokens`
- embedding: `embedding`
- rerank/rrf/bm25: `rerank|\bRRF\b|reciprocal rank|bm25`
- dedup/consolidate: `dedup|consolidat|supersed`
- compaction/summarize: `compact|summariz|summaris`
- injection/sanitize: `prompt.?injection|sanitiz|escapeXml|redact|mask`
- timeout/retry: `timeout|backoff|retry|retries`
- rate-limit/quota/credit: `rate.?limit|quota|credit|billing`
- postgres/pgvector: `pgvector|postgres|psycopg|asyncpg`
- cache: `\bcache\b|lru`
- recap/digest/streak: `recap|digest|streak|journal|diary`
- citation: `citation|provenance|verbatim_quote|source_ref`
- export/import: `\bexport\b|\bimport_?\b.*package|portable|hmpkg`
- ocr/pdf/docx: `\bocr\b|\bpdf\b|docx|pptx`
- browser/cdp/playwright: `playwright|\bcdp\b|chromium|puppeteer`
- mermaid/diagram: `mermaid|diagram`
- websearch/fetch: `web.?search|firecrawl|curl_cffi|trafilatura|scrap`
- safety/guardrail: `guardrail|safety|moderation|jailbreak`
- student/education: `\bstudent|\bcourse\b|\buniversity|\bstudy\b|flashcard|exam`
- privacy/gdpr/delete: `gdpr|privacy|hard.?delete|right to be forgotten|erase`

The census located every unit that touches a subsystem of ours; each located unit was then outlined or read as the rows above state. Counts of files and matches:

| Pattern group | TencentDB-Agent-Memory (files / matches) | octop-memory (files / matches) | octop-browser (files / matches) |
|---|---:|---:|---:|
| arabic | 2 / 5 | 0 / 0 | 0 / 0 |
| multilingual-nonCJK | 0 / 0 | 0 / 0 | 0 / 0 |
| tokenize/tokens | 33 / 233 | 4 / 4 | 1 / 1 |
| embedding | 85 / 1258 | 14 / 154 | 0 / 0 |
| rerank/rrf/bm25 | 86 / 540 | 17 / 87 | 0 / 0 |
| dedup/consolidate | 83 / 244 | 61 / 261 | 1 / 1 |
| compaction/summarize | 96 / 509 | 45 / 218 | 1 / 5 |
| injection/sanitize | 81 / 357 | 13 / 62 | 10 / 49 |
| timeout/retry | 294 / 2679 | 59 / 316 | 28 / 177 |
| rate-limit/quota/credit | 103 / 1370 | 12 / 68 | 1 / 2 |
| postgres/pgvector | 2 / 4 | 70 / 672 | 0 / 0 |
| cache | 138 / 602 | 24 / 97 | 12 / 42 |
| recap/digest/streak | 56 / 109 | 82 / 1106 | 0 / 0 |
| citation | 30 / 83 | 71 / 329 | 0 / 0 |
| export/import | 992 / 5718 | 63 / 378 | 5 / 9 |
| ocr/pdf/docx | 2 / 5 | 0 / 0 | 0 / 0 |
| browser/cdp/playwright | 3 / 5 | 0 / 0 | 49 / 755 |
| mermaid/diagram | 22 / 120 | 0 / 0 | 0 / 0 |
| websearch/fetch | 2 / 2 | 0 / 0 | 0 / 0 |
| safety/guardrail | 35 / 67 | 3 / 5 | 2 / 2 |
| student/education | 99 / 318 | 32 / 82 | 22 / 119 |
| privacy/gdpr/delete | 6 / 8 | 25 / 124 | 13 / 56 |

Text files scanned: TencentDB-Agent-Memory 1216, octop-memory 270, octop-browser 97 (all tracked files except images, videos, archives, lock files).
