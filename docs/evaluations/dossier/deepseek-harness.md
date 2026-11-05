# deepseek-harness evaluated against the Eulen backend

## 0. Scope facts

| Item | Value |
|---|---|
| Source | https://github.com/deepseek-ai/deepseek-harness, branch `master`, commit `86a402200d95fecef4529d969836f1fe13c6cb0d` (committer date 2026-10-15 20:22:44 +0800) |
| Source licence | MIT (`LICENSE`, "Copyright (c) 2026 DeepSeek") |
| Source size | 16,225 tracked files; 5,176 `.ts`, 658 `.tsx`, 4,491 `.md`, 52 `.py` |
| Source runtime | TypeScript monorepo on Node (`package.json:8-10` engines `^22.19.0 || >=24.0.0`); Python SDK `python/sdk/pyproject.toml` (`0.0.0.dev0`, `requires-python >=3.10`) |
| Source wire protocol | DeepSeek Messages (`/v1/messages`, `anthropic-version` header): `packages/llm/llm-deepseek/src/adapter.ts:138-150`, `README.md:83-85` |
| Our project | `aimware-ai/eulen-backend`, `main` = `6e97525fdd88f49730d69082d7fad23a363eec60` (2026-10-13), worktree branch `claude/deepseek-harness-evaluation-gbs5dk` |
| Our runtime | Python 3.13.16 (`.python-version` 3.13, `requires-python >=3.13,<3.14`), `uv sync --frozen` succeeded; `pytest tests/eulen/inference tests/eulen/chat` = 262 passed, 323 skipped |
| Our provider route | DeepInfra, OpenAI-compatible chat completions via the `openai` SDK (`eulen/inference/client.py:661,724`); [DECIDED] `EULEN_BACKEND_ARCHITECTURE.md` §31 rows 11, 12 |
| Governing documents consulted | `CLAUDE.md`, `EULEN_BACKEND_ARCHITECTURE.md` §8, §31, §33, `OPERATIONS.md`, `doc/repo-research/GROUP1_QUANTMIND_DEEPSEEK_HARNESS.md` |

## 1. Findings

Three findings were proven. Section 2 carries every other item with its proof of rejection.

### F1. A turn's outcome is derived from the finish reason and from the presence of visible content

**What is useful and where in the source**

- A completed stream that carries no content is classified as a provider-boundary failure with the code `EMPTY_RESPONSE`, and that code is in the default retryable set. `packages/llm/llm-deepseek/src/translate.ts:149` (raises on zero blocks with a `stop` reason); `packages/llm/llm/src/error.ts:33-42` (code definition and rationale); `packages/llm/llm/src/retry-policy.ts:18-24` (default retryable codes); `packages/llm/llm-pi-ai/src/stream.ts:96-107` (the same mapping for the OpenAI-compatible adapter path); `docs/subsystems/llm-streaming.md:304` (adapter contract line).
- A reasoning-only stream is not treated as empty in the source. Archived note `.agents/notes/archived/bug-fix/2026-07-24-empty-model-response-is-retryable.md`, section "Alternatives considered", rejects classifying reasoning-only responses as empty.
- A `max-tokens` finish is recorded as its own turn-end reason and its tool calls are not dispatched. `packages/core/agent-loop/src/agent.ts:547` (returns before tool dispatch at `:549-555`); `docs/subsystems/llm-streaming.md:368`. The user-facing consequence is recorded in archived note `.agents/notes/archived/bug-fix/2026-08-12-max-tokens-turn-end-notice.md` (problem: a provider-truncated answer "read as a normal completion").
- The archived notes are sealed history (`.agents/notes/README.md`, "Archiving and deletion"); the code citations above are the current-behaviour evidence.

**Why**

- In our code the finish reason is carried by the client and read by nothing else, so a completion that is empty or ended at the output bound is stored and reported as a normal completion (traced and executed below).

**How the source does it**

- The adapter inspects the terminal event together with the number of content blocks; the failure goes through the retry path with a bounded budget; the turn records the finish reason as a distinct turn-end reason.

**Proof**

- Trace, our code. `eulen/inference/client.py:325-340` and `:380-388` define `Completion.finish_reason` and `Finished.finish_reason`; `:693` and `:764` populate them. No code outside `client.py` reads either field (`grep finish_reason` over `eulen/` returns only `client.py` lines 30, 333, 386, 693, 713, 735-736, 764). `eulen/chat/turn.py:359-390` (`translate`) keeps only `provider_request_id` from `Finished` (`:388-389`). `eulen/chat/turn.py:1254-1316` (`_finish`) sets `GenerationStatus.COMPLETE` (`:1285-1289`) and stores `record.answer` (`:1304`) with no condition on the finish reason or on the answer being non-empty; `:1056-1058` publishes `done`. Every other consumer reads only `.message.content`: `eulen/chat/turn.py:1166` (corrective regeneration), `eulen/agent/council.py:417,442,467` (Council takes, reviews, synthesis), `eulen/agent/deep_research.py:597` (the report). `eulen/chat/turn.py:536-538` documents that an assistant row holding `""` is "a turn that has not answered yet".
- Existing test pinning the behaviour: `tests/eulen/inference/test_client.py:82` (`test_a_null_content_stream_ends_with_an_empty_string`) asserts that a stream with no content completes normally.
- Executed P1. An `InferenceClient` was built over the suite's `MockTransport` fixtures (`tests/eulen/inference/conftest.py`), each streamed event was passed through `eulen.chat.turn.translate` into a `TurnRecord`. Results: (a) role-only delta, `finish_reason: stop`, `completion_tokens: 2` → `answer=''`, client events `['usage']`; (b) reasoning delta only, `finish_reason: length`, `completion_tokens: 32000` → `answer=''`, client events `['reasoning','usage']`; (c) partial answer text, `finish_reason: length` → partial `answer`, client events `['delta','usage']`. None of the three produces any client-visible signal that distinguishes it from a complete answer.
- Measured prevalence in our recorded real-route runs. `eval/thinking/runs/primary.jsonl`, `holdout.jsonl`, `layout-ab.jsonl`: 1,091 generations, 982 with `status: complete`. One complete generation has `answer_characters: 0` (0.10% of 982): `primary.jsonl`, unit `edu-assessment-validity|en|low`, turn 2, `generation_id 48e957c5-da5a-4e6f-97f7-780f3c4e5075`, `output_tokens 2`, `reasoning_characters 3`, `settled_credits 1.627241`, `ledger_status settled` (the student-side ledger settled a charge for it). The case carries 3 reasoning characters and the source counts reasoning content as content, so the source's rule does not classify it as empty; the finding's criterion (no visible answer text and no tool call) is stricter than the source's.
- Length-ended turns: the runs do not record `finish_reason`, so their frequency is not measurable from them. Output tokens against the production caps (`config/base.py`: 16,000 / 32,000 / 48,000 / 64,000 by wire effort when these runs were recorded, doubled to 16,000 / 64,000 / 96,000 / 128,000 on 2026-11-05): 0 of 982 reach 90% of their cap except one `low`-effort row at 17,007 tokens (16,099 reasoning) whose answer ends normally.
- Our structured path already treats `length` as a typed failure (`tests/eulen/inference/test_structured.py:212`); the chat, Council and Deep Research paths do not.

**References**

- `eval/thinking/REPORT.md` (production-route run); `eval/thinking/runs/*.jsonl`; `EULEN_BACKEND_ARCHITECTURE.md` §26.3 (typed error vocabulary), §31 rows 11 and 59.
- No [DECIDED] or [OPEN] item decides finish-reason handling in chat (`grep` of `EULEN_BACKEND_ARCHITECTURE.md` for `finish_reason`, `output bound`, `cut off`, `empty answer` finds none).

**Exact target point**

- `eulen/inference/client.py`: `Completion`/`Finished` (`:325-340`, `:380-388`), `complete` (`:651-695`), `stream` (`:697-766`).
- `eulen/chat/turn.py`: `translate` (`:359-390`), `run` (`:1023-1033`, `:1056-1058`), `_finish` (`:1254-1316`), regeneration (`:1150-1166`).
- `eulen/agent/council.py:417,442,467`; `eulen/agent/deep_research.py:597`.
- `eulen/chat/streaming.py:66` (`EventKind`) and `eulen/chat/models.py:409-470` (`Generation`) for any client-visible outcome; `tests/eulen/inference/test_client.py:82`, `tests/eulen/chat/` for tests.

**Adoption type**

- Native rewrite (enhancement). A client-visible outcome touches the stream event vocabulary (`streaming.EventKind`, §26.3) and, if the finish reason is persisted, the `generations` schema and a migration (`CLAUDE.md` §8.7 critical layers).

### F2. Provider refusals are classified by cause, and the refusal's status and request id are kept

**What is useful and where in the source**

- Provider failures are normalised into stable codes `AUTH`, `QUOTA` (HTTP 402 or quota wording), `RATE_LIMIT`, `CONTEXT_WINDOW_EXCEEDED`, `INVALID_REQUEST`, `SERVER`, `HTTP_<status>`, and carry `status`, `providerRetryAfterMs` and `requestId`. `packages/llm/llm-deepseek/src/transport.ts:22-44`; `packages/llm/llm/src/error.ts:28` (`QUOTA_EXCEEDED_CODE`), `:97-103` (`isQuotaExceededError`); `docs/subsystems/llm-streaming.md:228-253` (`LlmFailure`).
- The design reason is recorded in `.agents/notes/implemented/architecture/2026-06-21-bounded-llm-request-recovery.md`, "Problem" (provider failures kept "only a message and usually a code"; status, retry delay and request id were discarded) and "Decision, Preserve failure facts without embedding policy" (authentication, quota, invalid request and overflow "keep distinct stable codes and are not transient by default").

**Why**

- In our code every 4xx other than 401/403/429 becomes one type with one message, and the only place the turn records the cause is a log field holding the exception class name.

**How the source does it**

- The adapter reads HTTP status, the error envelope's `type`/`code`/`message`, `Retry-After` and the request-id header at the response boundary and maps them to one code before any consumer sees the failure.

**Proof**

- Trace, our code. `eulen/inference/client.py:449-492` (`translate`): 401/403 → `ProviderRejectedRequestError` with a fixed message; 429 → `ProviderBusyError`; every other status in 400-499 → `ProviderRejectedRequestError(status, "The provider refused the request with status N.")` (`:481-485`). `eulen/chat/turn.py:1023-1033` converts any `InferenceError` to `ErrorCode.PROVIDER_UNAVAILABLE` and passes `cause=type(failure).__name__` to `_fail` (`:1318-1352`), which logs only that class name; `status_code` is never logged there. `eulen/inference/metered.py:104-132` (`reported`) takes no action and logs nothing for `ProviderRejectedRequestError`. `Completion.provider_request_id` exists only on success (`client.py:333-338`).
- Executed P2 (`InferenceClient.complete` over `MockTransport`): HTTP 402 (spending-limit body), HTTP 400 (context-length body), HTTP 400 (invalid parameter) and HTTP 413 each raise `ProviderRejectedRequestError` with the identical message `The provider refused the request with status N.`; they differ only in the `status_code` attribute. HTTP 429 raises `ProviderBusyError`.
- Real event in our recorded run. `eval/thinking/REPORT.md` §4a: the production-route run "was interrupted ... at 121 of 504 turns, when the DeepInfra account reached its user-set spending limit"; "the refusal is a `402` naming the limit". The 109 failed rows in `eval/thinking/runs/*.jsonl` all carry `status: failed`, `error: provider_unavailable`; no column records the cause.
- Unverified: the exact body wording DeepInfra returns for a 402 and for a context overflow (see §3.1, U1); the status-based part of the classification rests on the recorded 402.

**References**

- `eval/thinking/REPORT.md` §4a; `tests/eulen/inference/test_client.py:604-625` (existing 5xx and 4xx tests); `EULEN_BACKEND_ARCHITECTURE.md` §20.5 and §26.3.

**Exact target point**

- `eulen/inference/client.py:125-137` (`ProviderRejectedRequestError`) and `:449-492` (`translate`); `eulen/chat/turn.py:1023-1033` and `:1318-1352`; the equivalent failure handlers at `eulen/agent/deep_research.py:528` and `eulen/agent/council.py:373`; `tests/eulen/inference/test_client.py:604-625`.

**Adoption type**

- Native rewrite (enhancement). An internal classification and log fields need no public-contract change; a new client-visible error code would touch the §26.3 typed vocabulary.

### F3. The public-address predicate of the SSRF guard admits IPv6 forms that embed an IPv4 destination

**What is useful and where in the source**

- Only globally reachable unicast addresses are public; IPv4-mapped IPv6 is classified by its embedded IPv4 address; translation and transition prefixes stay blocked; the active DNS64 prefix is discovered with RFC 7050 (`ipv4only.arpa`) and addresses under it are validated by their embedded IPv4 address. `packages/web/web-fetch-http/src/network.ts:54-64` (`isPublicIpAddress`), `:112-159` (prefix discovery and RFC 6052 extraction for prefix lengths 32/40/48/56/64/96), `:90-110` (use in resolution).

**Why**

- `eulen/knowledge/external/guard.py:292-325` states its purpose as one positive predicate in which the embedded address "is what is validated", and unwraps IPv4-mapped and the well-known NAT64 prefix. The IPv4-compatible and IPv4-translated forms are admitted, and so is a non-well-known NAT64 layout, because prefixes are not discovered (P3).

**How the source does it**

- The predicate accepts only the `unicast` range of the address library, so transition and translation ranges are not public; discovered NAT64 prefixes are resolved once per request when an IPv6 answer is present.

**Proof**

- Executed P3 (`_is_globally_routable` in `eulen/knowledge/external/guard.py`): `::ffff:127.0.0.1` → False; `64:ff9b::a9fe:a9fe` → False; `2002:7f00:1::1` (6to4, 127.0.0.1) → False; `2002:a9fe:a9fe::1` → False; Teredo `2001:0:4136:e378:8000:63bf:80ff:fffe` → False; `fe80::5efe:7f00:1` → False; `::7f00:1` (IPv4-compatible, embeds 127.0.0.1) → **True**; `::ffff:0:7f00:1` (IPv4-translated, embeds 127.0.0.1) → **True**; `2a00:1450:4001:64:0:a:0:1` (an RFC 6052 /64 layout embedding 10.0.0.1, prefix not discoverable without RFC 7050) → **True**. For the first two True cases Python's `ipaddress` also reports `is_global=True`.
- Existing tests cover mapped and well-known NAT64 forms only: `tests/eulen/knowledge/external/test_guard.py:141,331-347`.
- Unverified: whether this host's network stack would route the admitted forms to the embedded IPv4 destination. Creating an `AF_INET6` socket fails in this environment (`OSError: [Errno 97]`), so reachability was not tested (see §3.1, U2). The proven fact is the guard's verdict.

**References**

- `eulen/knowledge/external/guard.py:292-325`, `EULEN_BACKEND_ARCHITECTURE.md` §21.4, §31 row 65.

**Exact target point**

- `eulen/knowledge/external/guard.py:159-166` (NAT64 constants), `:292-325` (`_is_globally_routable`), `:427-467` (`resolve_and_pin`); `tests/eulen/knowledge/external/test_guard.py:141,331-347`.

**Adoption type**

- Native rewrite (enhancement). The security-boundary layer is a `CLAUDE.md` §8.7 critical component.

## 2. Rejected

Every row carries its proof. "Ours" cites the Eulen file and line; "Source" cites the harness file and line.

| ID | Item | Proof of rejection |
|---|---|---|
| R1 | Wire rules cited by `doc/repo-research/GROUP1_QUANTMIND_DEEPSEEK_HARNESS.md` §2.2-2.3 (never-null assistant content, `reasoning_content` passback, `role: tool` results, `include_usage`, effort mapping) | Source: the cited file is now a Messages serializer of 169 lines (`serialize.ts:57-169`), tool results are `tool_result` blocks inside user messages (`:120-121,125`) and reasoning is a `thinking` block (`:31-34`); the prior document examined 7,807 files, the current tree has 16,225. Ours: the same rules are implemented for the chat-completions route: `eulen/inference/wire.py:204-300` (null content becomes `""` only in `assistant_from_provider`), `:362-395` (`serialise`), `eulen/inference/client.py:613-634` (effort in `extra_body`, purpose header), `:724-725` (`include_usage`). |
| R2 | Reasoning-effort ladder `off|low|high|max` and `thinking: disabled` for internal calls (`serialize.ts:147-156`) | Ours: [DECIDED] §31 row 16 ("`low` for internal calls and `none` never sent", founder 2026-08-25 and 2026-09-20); `OPERATIONS.md:1239-1244` records the cost of that decision as intended. Conflicts with a [DECIDED] item. |
| R3 | Prefix-cache discipline: auxiliary calls append, dynamic content after the stable prefix, Council roles as trailing messages (`llm-deepseek/README.md:179-181`, `summarizer.ts:25-31`) | Ours, implemented and measured: `eulen/inference/context.py:28-60` (placement; grounded turns cached 9.6% against 34.6% before the passages moved behind the history, `eval/economics/REPORT.md`), `eulen/chat/compaction.py:134-144`, `eulen/chat/titles.py:57-59`, [DECIDED] §31 row 14, `EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 4 (Council layout caches 62.4% of input, saves 46.8%, `eval/launch/prefix_cache.json`). |
| R4 | Compaction design: eight-section checkpoint with "(none)", prior-checkpoint merge rule, fail-closed on `max_tokens` and on an empty summary, token-pressure trigger, prune before summarise, overflow retry (`compaction-basic/src/summarizer.ts:32-67,169-170,196-211`; `src/index.ts:158-176,190-234,292-300`) | Ours: no code outside tests calls `compaction.due`, `sources_for`, `request_messages` or `SummaryCache.get/set` (`grep` over `eulen/`: only `eulen/chat/runtime.py:30,77,184` constructs and stores a `SummaryCache`); `TurnRunner.assemble` (`eulen/chat/turn.py:855-881`) passes no `summary`; `Purpose.COMPACTION` appears only at `eulen/accounts/ledger.py:83,97`. There is no execution path to benchmark, and summary quality on the provider route cannot be measured (U1). |
| R5 | Usage-anchored token estimation (last provider-reported usage plus an estimated delta; `token-meter/README.md` Summary, `estimate.ts:13,19`) | Executed P4 on our recorded turns (`eval/thinking/runs/*.jsonl`, ungrounded turns k≥2, n=220), anchored estimate = previous turn's reported prompt tokens + `eulen.inference.tokens.count_text` of the previous answer and the new question + 8 framing tokens: median absolute error 2.85%, p90 8.07%, within ±10% 96.36%. The recorded estimator values, taken before the script correction: over `primary`'s ungrounded turns k≥2 (221 rows, of which the anchored benchmark above reports 220) median absolute error 4.20%, p90 12.31%; over `primary` and `holdout` together (n=305) 4.20% and 12.02%; mean signed error −9.4% on Arabic and +0.3% on English over those runs' 766 settled turns. (The 4.04% and 10.87% this cell first carried reproduced against no population of the committed rows, and the −8.0%/+0.47% pair pooled runs from both sides of the correction; both corrected in place 2026-10-23.) The corrected estimator is documented at 89.8% pooled within ±10% (`eulen/inference/tokens.py:208-243`, `eval/economics/REPORT.md` §7.3), over `layout-ab`'s 216 settled turns — a different population from this benchmark's. Gain over the documented figure: 6.6 points. (The 95.0% this cell first carried reproduced against no run; corrected in place 2026-10-23.) The source's own estimator is a fixed 4 characters per token (`estimate.ts:13`). The benchmark emulates the described design; the source code was not executed (U3, U4). |
| R6 | Context-overflow handling: `CONTEXT_WINDOW_EXCEEDED` classification, overflow-triggered compaction retry, usage-based silent-overflow detection (`error.ts:83-89`, `compaction-basic/src/index.ts:190-234`, `llm-pi-ai/src/stream.ts:79-95`) | Ours: the budget is 262,144 tokens (`config/base.py:470`) against a native window of 1,048,576 (`EULEN_BACKEND_ARCHITECTURE.md:552`); the largest estimate error in the recorded runs is 16.5%, which puts the worst case at about 305,400 tokens. The window cannot be reached through estimator error. |
| R7 | Tool-loop guards: repeat reminder, per-tool timeout, hidden budgets, round-robin merge (`guard/repeat-tool-reminder/src/index.ts`, `guard/timeout-policy/src/index.ts`, `tool-web/src/search.ts:258-293`) | Ours, implemented: `eulen/agent/toolloop.py:74-93,215-293`, [DECIDED] §31 row 45; ours is stricter (an identical call is never re-executed). Executed P5: after a first call times out, the identical retry is answered with the repeat reminder and not executed. The source counts failed and denied calls as repeats (`repeat-tool-reminder/src/index.ts`, comment on `observe`), so it gives no basis for treating failures differently; the frequency of this case is unmeasured. |
| R8 | Parallel execution of tool calls (`.agents/notes/implemented/feature/*parallel-tool-call-execution*`, `agent-loop` `maxParallelToolCalls`) | Ours: calls run sequentially (`eulen/agent/toolloop.py:236-246`); Deep Research is a durable background job (`eulen/agent/deep_research.py:1-3`) with at most 8 queries per run (`config/base.py:1515`). No real-route Deep Research trace exists in `eval/` (`grep` for `tool_calls`/`deep_research` finds only `eval/papers/free-stack-v2/router-*.jsonl` and `eval/launch/firecrawl_vs_elicit.json`), so the number of calls per completion is unmeasured and no latency benefit can be shown. |
| R9 | Tool-result pruning, spill files, output retention (`compaction-tool-result-pruner`, `spill/*`, `util/output-retention`) | Ours: `ResearchBudget` bounds a run's tool output (`eulen/agent/research_tools.py:96-140`; `config/base.py:1507,1515,1518`: 30 results, 8 queries, 20,000 characters per run); transcript growth is bounded without pruning. |
| R10 | Dropping tool calls of a `max-tokens` response (`docs/subsystems/llm-streaming.md:368`, `agent.ts:547`) | Executed P6: in our loop truncated arguments (`{"query": "titration of diprot`, `{"query"`) are not executed and return `These arguments could not be read` (`eulen/agent/toolloop.py:276-280`); a complete call executes. Provider acceptance of invalid argument JSON replayed in history is unverified (U1). |
| R11 | Clock context (`context/time-context/src/index.ts:134`, refresh default 600000 ms) | Ours: no model-facing prompt carries a date or time (`grep` over `eulen/inference/*.py`, `eulen/chat/turn.py`, `eulen/agent/*.py` finds only `eulen/agent/tasks.py:252`, a ledger reference). Measured: 0 of 108 distinct question turns in `eval/thinking/runs/*.jsonl` match a time-relative pattern (today, this week, latest, deadline, Arabic equivalents). No demonstrated demand; benefit not provable without the provider (U1). |
| R12 | Scheduler semantics (`packages/schedule`) | Ours, implemented: `eulen/agent/scheduling.py:1-30,74-147` (5-minute floor, explicit zone, RFC 3339 UTC, DST gap skipped, overlap resolved to the earlier instant), [DECIDED] §31 row 43. |
| R13 | Skill catalog, progressive disclosure, invocation policy (`packages/skill/*`, archived note `2026-07-28-skill-invocation-policy`) | Ours, implemented: `eulen/agent/skills.py:1-70,150-190`; skills are invoked by the student only and folded into that turn; the model never invokes one, so a model/user invocation split has no consumer; [DECIDED] §31 row 46. |
| R14 | Goal, Ralph, workflow and subagent orchestration (`packages/goal`, `workflow`, `subagent`) | Ours: Deep Research stop condition and honest end states `SATURATED`, `BATCH_CEILING`, `CREDIT_CEILING`, `CANCELLED` (`eulen/agent/deep_research.py:391-486`), [DECIDED] §31 rows 41, 42; fork prefix-cache saving measured (`eval/launch/prefix_cache.json`). |
| R15 | "Model Experience / Token effect / KV Cache effect" documentation convention (222 of 276 READMEs) | Ours, implemented and lint-enforced: [DECIDED] §31 row 19; present in module docstrings (`eulen/inference/wire.py:4-33`, `eulen/chat/compaction.py:4-17`, `eulen/agent/toolloop.py:3-17`). |
| R16 | HTML conversion depth ceiling of 512 (`tool-web/src/fetch.ts:112-120,247`) | Executed P7 on our `strip_hidden_elements` plus `boundary._extract_text`: nesting depth 100, 512, 2,000, 20,000, 200,000 → sanitise 0.000-0.001 s; extraction 0.009 s at depth 100 and 0.18-0.19 s at every deeper level; no exception, no growth with depth (libxml2 caps nesting; content below the cap is dropped: extracted length 400 at depth 100, 0 at depth ≥512). Extraction runs in a thread (`eulen/knowledge/external/boundary.py:450`); body cap `fetch_max_bytes = 5,000,000` (`config/base.py:1210`). The source also omits content beyond its ceiling. |
| R17 | Fetch network policy: pinned address set, redirect handling, same-origin redirect refusal (`web-fetch-http/src/network.ts:75-110,191-212`, `policy.ts:56-67`) | Ours, implemented: resolve, validate every answer and pin per hop (`eulen/knowledge/external/guard.py:36-39,427-467`; libcurl `--resolve`, `:219-234`). The same-origin refusal is not compatible with a fetch ladder that follows redirects and re-validates each hop (`guard.py:36-39`). The NAT64/transition part of `network.ts` is carried by F3. |
| R18 | Vendor search providers: Perplexity (`web-search-perplexity/src/provider.ts:104`, `/chat/completions`), Exa (`web-search-exa/src/provider.ts:101`, `/search`), DeepSeek (`web-search-deepseek/src/provider.ts:34,218-238`, Messages API, one search = one model turn) | Ours: [DECIDED] §31 row 30 (a vendor's synthesis endpoints are never called), row 32 (Brave primary, Tavily secondary), §33.1 item 6 (Exa not adopted: $7 per 1,000 searches, trains on query text below Enterprise, 60% open-access eligible against 90%), row 11 (DeepInfra route). Conflicts with [DECIDED] items. |
| R19 | Session-title normalisation (`session-title/src/normalize.ts:1-71`: escape sequences, control and directional characters, byte-safe truncation) | Executed P8: `eulen/chat/titles.py::clean` leaves newlines, ESC sequences, NUL, bidi override/isolate and zero-width characters in the stored title. Measured on 981 real answers (`eval/thinking/runs/*.jsonl`): 0 contain C0/C1 controls, bidi overrides/isolates or zero-width characters; 2 Arabic answers contain LRM/RLM/ALM, which the source's `DIRECTIONAL_CONTROL` pattern (`normalize.ts:12`) would strip; 182 Arabic answers contain tatweel. The title call carries no attachments (`eulen/chat/jobs.py:290`, `wire_history(path)` with no attachment map). No natural occurrence; part of the source's rule conflicts with legitimate Arabic output. |
| R20 | Schema-driven secret redaction (`settings/src/redact.ts`) | Ours, broader: `eulen/observability/redaction.py:1-80` (credential-named fields, content fields, credential-shaped free text, every live configured secret), applied in the logging formatter and Sentry `before_send`. |
| R21 | Request-extension fields `dsh_session_log`, `dsh_plugin_packages`, anonymous-id and session headers (`docs/deepseek-llm-api-wire-extensions.md:5,22-31,160`) | Source: sent to the official endpoint and any configured gateway; `dsh_session_log` uploads user and assistant content, tool arguments and results (`:160`). Ours: route is DeepInfra ([DECIDED] §31 row 11); purpose header already present (`eulen/inference/client.py:63`). |
| R22 | Messages-protocol features: Files API, request-image offload, `systemPromptUpdate: in-history`, `tool_addition`/`tool_removal` blocks, `anthropic-beta` headers (`llm-deepseek/README.md:53,83-85,95-101`) | Ours: chat-completions route (`client.py:661,724`); the served model is text-only (`EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 5). Whether the DeepInfra route reads a mid-history system message as the effective prompt is unverified (U1). |
| R23 | Retry executor `llm-retry` (`llm-retry/src/index.ts`, `retry-policy.ts:14-24`: 5 retries, 500 ms to 10 s, jitter 0.1) | Ours, implemented by a different mechanism: SDK retries with `max_retries` (`eulen/inference/client.py:536-546`), a timed-out request is never retried (`:571-583`; `tests/eulen/inference/test_client.py:786`), a busy provider is retried and then reported (`:804`), admission queue and breaker (§20.5). The `EMPTY_RESPONSE` and failure-facts parts are carried by F1 and F2. |
| R24 | Stream idle watchdog, 300000 ms default (`adapter.ts:68-77`, `llm-deepseek/README.md:63`) | Ours, implemented: total-stream deadline `eulen/inference/client.py` (`InferenceClient.stream_deadline`), sized per rung to its output bound; derived from the 26-minute stream in `eval/thinking/REPORT.md` §3.5. |
| R25 | Credential references and format check (`llm-deepseek/README.md:119`) | Ours, implemented: `eulen/inference/client.py:73-216` (reference resolved per request, shape check, errors name the entry point and never the key). |
| R26 | Scriptable wire-fault mock server (`test-support/llm-mock-server`) | Ours: fault injection at `tools/capacity_sim/provider.py:109-127` (429, 5xx, stall, output truncation probabilities) and `MockTransport` fixtures (`tests/eulen/inference/conftest.py`); the source server speaks the Messages protocol. |
| R27 | `python/sdk` and `python/sdk-runtime` as a dependency | `python/sdk/pyproject.toml`: version `0.0.0.dev0`, depends on `deepseek-harness-runtime-bin`, a bundled Node CLI; `python/README.md`: the SDK drives the harness "as a subprocess" over JSON-RPC on stdio; `package.json:8-10` requires Node `^22.19.0 || >=24.0.0`. Ours: no subprocess use in `eulen/` (`grep` for `subprocess|Popen|create_subprocess`: no match) and no coding-agent surface. |
| R28 | Browser, desktop and web-client packages (`packages/client/*`, `apps/web`, `apps/desktop*`, `website`, host directory pickers, frontend server) | Ours: 0 tracked files with extension `.ts`, `.tsx`, `.css`, `.jsx`, `.vue`, `.svelte` (`git ls-files`); backend scope `EULEN_BACKEND_ARCHITECTURE.md` §1. |
| R29 | Local-machine coding-agent tooling (sandbox, shell, terminal, ssh, subprocess, fs, lsp, ptc, computer-use, browser-use, worktree, jobs, todo, plan, MCP, workspace context, agent-instructions) | Ours: no subprocess use in `eulen/`; no MCP reference in `eulen/`, `config/` or `pyproject.toml` (`grep -i mcp` matches only a tokenizer cache file); no file-editing agent surface. |
| R30 | Event-sourced JSONL session store, formats v0-v4, projections, snapshots, storage backends | Ours: Postgres, [DECIDED] §31 row 3; conversation tables in `eulen/chat/models.py`. |
| R31 | DeepSeek account login and local credential store (`credentials/*`, `llm-deepseek-account`, `llm-deepseek-api-key`, `identity/*`) | Ours: OIDC behind an interface, [DECIDED] §31 row 6; provider key by environment reference (`client.py:190-216`). |
| R32 | Telemetry, feedback, OTel (`telemetry/*`, `feedback/*`, `session-telemetry*`) | Ours: Tinybird and Sentry, [DECIDED] §31 row 68. |
| R33 | Plugin-framework plumbing of the source's own runtime (Cordis, Typert, gateway, boot, bundles, ACP, SDK server, presets, scope, tools registry, vendored libraries) | Not importable from Python; no equivalent seam in `eulen/` (modular monolith, [DECIDED] §31 row 2). |
| R34 | Repository process: CI, scripts, `.github`, benchmarks, agent-note process, prose-hygiene skills, `docs/defensive-patterns` (TypeScript/UI architecture rules), postmortems | Read: `docs/defensive-patterns/general.md`, `conversation-and-session.md`, `remote-and-api.md` and `.agents/skills/dsh-trim-cot-leakage/SKILL.md`; the rules concern TypeScript lifecycle, UI components and the source's remote API. Ours: own CI (`.github/workflows/ci.yml`), pre-commit, `CLAUDE.md`. No measurable product effect. |
| R35 | Attachments and Office conversion (`attachment/*`, `document/office-to-pdf`, `skill-office`) | Ours: one file per upload request (`eulen/chat/attachment_router.py:243`), ingestion engines [DECIDED] §31 rows 25-28; the source stores local files for a coding agent. |
| R36 | `llm-pi-ai` multi-provider library adapter | Ours: `openai` SDK plus owned serialisation, [DECIDED] §31 row 12. |
| R37 | Finalising the delivered prefix of a cancelled stream (`.agents/notes/implemented/architecture/2026-08-10-cancelled-stream-prefix-finalize.md`, `agent.ts:462-503`) | Ours, implemented: an interrupted turn stores the partial answer (`eulen/chat/turn.py:1005-1022,1304`) and `wire_history` replays non-empty assistant rows (`:350-355`). |

## 3. Coverage ledger

### 3.1 Unverified items

| ID | Unverified item | Reason |
|---|---|---|
| U1 | Live behaviour of the DeepInfra route: empty-completion rate, `finish_reason` frequency, 402 and overflow body wording, acceptance of invalid tool-argument JSON in history, mid-history system-message handling, compaction summary quality | `curl` to `api.deepinfra.com` and `api.deepseek.com` returns proxy `403` (`connect_rejected`); no `INFERENCE_*` credential in the environment |
| U2 | Whether the host network routes the IPv6 forms admitted in P3 to their embedded IPv4 destination | `socket.socket(AF_INET6)` raises `OSError: [Errno 97]` in this environment |
| U3 | The source's TypeScript code and tests were not executed; the source's own measurements (for example conversion depth 512 ≈ 0.15 s) were not reproduced | no `pnpm install` performed; source evaluated by reading |
| U4 | R5 emulates the design described in `token-meter/README.md`; the source meter was not run | as U3 |
| U5 | Recorded estimates in `eval/thinking/runs` predate the script correction in `eulen/inference/tokens.py`; the corrected estimator cannot be re-run on them | full prompts are not stored in the runs |
| U6 | Source files not read are classified from package README descriptions and file inventory only (rows marked "sources not read") | scope of examination |
| U7 | `finish_reason` is not recorded in `eval/thinking/runs`; length-ended turn frequency is unmeasured | field absent |
| U8 | Our own modules not listed in §3.2 were not read | scope of examination |

### 3.2 Executed probes and data scans

| ID | Probe (executed in `uv run` on Python 3.13.16 against this checkout) | Result |
|---|---|---|
| P1 | Built `InferenceClient` over `tests/eulen/inference/conftest.py` fixtures (`build_client`, `stream_response`, `chunk_payload`); streamed three provider responses and folded each event through `eulen.chat.turn.translate` into `TurnRecord`: empty content with `finish_reason stop`; reasoning only with `finish_reason length`; partial answer with `finish_reason length` | `answer ''`, events `['usage']`; `answer ''`, events `['reasoning','usage']`; partial answer, events `['delta','usage']` |
| P2 | `InferenceClient.complete` over `MockTransport` returning HTTP 402, 400 (context-length body), 400 (invalid parameter), 413, 429 | 402/400/400/413 → `ProviderRejectedRequestError`, identical message, differing `status_code` only; 429 → `ProviderBusyError` |
| P3 | `eulen.knowledge.external.guard._is_globally_routable` over ten IPv6 forms | `::7f00:1`, `::ffff:0:7f00:1`, `2a00:1450:4001:64:0:a:0:1` admitted; the other seven refused (F3) |
| P4 | Anchored estimate versus recorded estimate on `eval/thinking/runs/*.jsonl` ungrounded turns k≥2 (n=220), token counts by `eulen.inference.tokens.count_text` | anchored median 2.85%, p90 8.07%, within ±10% 96.36%; recorded median 4.04%, p90 10.87% |
| P5 | `eulen.agent.toolloop._execute` with a tool that exceeds its timeout on the first call, identical arguments on the second | first: timeout notice; second: not executed, repeat reminder |
| P6 | `eulen.agent.toolloop._execute` with truncated and complete argument JSON | truncated: not executed, `These arguments could not be read…`; complete: executed |
| P7 | `strip_hidden_elements` then `boundary._extract_text` on HTML nested 100, 512, 2,000, 20,000, 200,000 levels | extraction 0.009 s then 0.18-0.19 s; no exception; extracted 400 characters at depth 100, 0 at depth ≥512 |
| P8 | `eulen.chat.titles.clean` on nine degenerate strings (newline, ESC/CSI, RLO, bidi isolate, zero-width/BOM, NUL/C0, tabs, multi-line injection, controls only) | every control and directional character is retained in the stored title |
| D1 | Scans of `eval/thinking/runs/{primary,holdout,layout-ab}.jsonl` (1,091 rows): empty answers, output tokens against caps, estimate error, cache hit, control and bidi characters, time-relative question patterns | figures in F1, R5, R11, R19 |

### 3.3 Our project units examined

| Our unit | Method |
|---|---|
| `CLAUDE.md` | read in full |
| `EULEN_BACKEND_ARCHITECTURE.md` | §8.6 and §8 header read; §31 and §33 read in full; §26.3, §20.5, §21.4 by search; other sections not read |
| `OPERATIONS.md` | lines 1230-1245 read; searched for compaction, balance, Deep Research |
| `doc/repo-research/GROUP1_QUANTMIND_DEEPSEEK_HARNESS.md` | read in full |
| `eulen/inference/wire.py`, `client.py`, `tokens.py` | read in full |
| `eulen/inference/context.py` | lines 1-140, 430-470 read |
| `eulen/inference/metered.py` | lines 95-140, 435-470 read |
| `eulen/chat/compaction.py`, `titles.py` | read in full |
| `eulen/chat/turn.py` | lines 330-600, 855-1366 read; callers found by search |
| `eulen/chat/jobs.py`, `eulen/chat/runtime.py`, `eulen/chat/streaming.py`, `eulen/chat/models.py` | targeted lines read |
| `eulen/agent/toolloop.py`, `scheduling.py` | read in full |
| `eulen/agent/skills.py` | lines 1-70, 150-215 read |
| `eulen/agent/research_tools.py` | lines 60-150 read |
| `eulen/agent/deep_research.py`, `council.py` | lines 1-60, 390-500, 590-600 and 410-470 read |
| `eulen/knowledge/external/guard.py` | read in full |
| `eulen/knowledge/external/sanitize.py`, `boundary.py` | lines 505-560 and entry points read; executed in P7 |
| `eulen/observability/redaction.py` | lines 1-80 read |
| `config/base.py` | settings found by search |
| `tests/eulen/inference/conftest.py`, `test_client.py`, `test_structured.py`; `tests/eulen/knowledge/external/test_guard.py` | read in part; fixtures reused in P1-P2 |
| `eval/thinking/runs/*.jsonl`, `eval/thinking/REPORT.md`, `eval/economics/*`, `eval/launch/*` | schema inspected, data scanned (D1), REPORT §3-§4a read |
| `tools/capacity_sim/provider.py` | fault parameters read |
| All other `eulen/`, `tools/`, `tests/`, `economics/`, `vendors/` modules | not read (U8) |

### 3.4 Source units: code, packages, applications (11,613 files)

| Unit | Files | Classification | Description | Method |
|---|---:|---|---|---|
| `packages/client/* (65 packages)` | 2634 | Rejected R28 | browser UI packages (chat, sidebar, settings, theme, shortcuts, …) | package names, README descriptions and file inventory; sources not read |
| `.github` | 58 | Rejected R34 | - | directory listing and file inventory; sources not read |
| `apps/cli` | 182 | Rejected R34 | - | directory listing and file inventory; sources not read |
| `apps/desktop` | 560 | Rejected R28 | - | directory listing and file inventory; sources not read |
| `apps/desktop-host` | 15 | Rejected R28 | - | directory listing and file inventory; sources not read |
| `apps/plugin-market-generator` | 18 | Rejected R34 | - | directory listing and file inventory; sources not read |
| `apps/web` | 511 | Rejected R28 | - | directory listing and file inventory; sources not read |
| `benchmarks` | 47 | Rejected R34 | - | directory listing and file inventory; sources not read |
| `native` | 79 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/acp (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/acp/acp` | 24 | Rejected R33 | Automation-only ACP (Agent Client Protocol) server for programmatic clients and maintainer… | README front-matter description and file inventory; sources not read |
| `packages/api (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/api/account-controller` | 11 | Rejected R33 | Account screens use authenticated Remote commands and a snapshot stream. The controller ex… | README front-matter description and file inventory; sources not read |
| `packages/api/gateway` | 38 | Rejected R33 | Typed Client-to-Host calls and streams: dispatch, validation, cancellation, reconnection, … | README front-matter description and file inventory; sources not read |
| `packages/api/job-controller` | 25 | Rejected R33 | Host and Client job control: the roster one session can see and one job's retained output,… | README front-matter description and file inventory; sources not read |
| `packages/api/remote-access` | 16 | Rejected R33 | Method-level Remote access control for non-owner Peers: role-based policy decisions, list … | README front-matter description and file inventory; sources not read |
| `packages/api/remotes` | 16 | Rejected R33 | Application Remote assembly: selects typed Host capabilities and forwarded events for Clie… | README front-matter description and file inventory; sources not read |
| `packages/api/session-controller` | 92 | Rejected R33 | Host and Client session control: create, resume, prompt, follow history, and project live … | README front-matter description and file inventory; sources not read |
| `packages/api/settings-controller` | 12 | Rejected R33 | Host Remote owner for settings and credential configuration surfaces, including redacted r… | README front-matter description and file inventory; sources not read |
| `packages/api/terminal-controller` | 31 | Rejected R33 | Interactive user terminals with execution-environment shell defaults, bounded screen recov… | README front-matter description and file inventory; sources not read |
| `packages/api/workspace-controller` | 26 | Rejected R33 | Host and Client workspace control: mutate workspace navigation and follow its complete pro… | README front-matter description and file inventory; sources not read |
| `packages/api/workspace-files` | 32 | Rejected R33 | Workspace file service for the web GUI: bounded reads and target-scoped filesystem watches… | README front-matter description and file inventory; sources not read |
| `packages/attachment (family index files)` | 3 | Rejected R35 | - | directory listing and file inventory; sources not read |
| `packages/attachment/attachment` | 14 | Rejected R35 | Durable image and file attachments for users and maintainers attaching, reusing, or debugg… | README front-matter description and file inventory; sources not read |
| `packages/attachment/attachment-local` | 26 | Rejected R35 | Local storage for your attached images below DSH_HOME, for users and maintainers choosing … | README front-matter description and file inventory; sources not read |
| `packages/boot (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/boot/app-boot` | 50 | Rejected R33 | Shared Loader boot support for dsh profiles and the temporary Python SDK runtime: environm… | README front-matter description and file inventory; sources not read |
| `packages/boot/cmdline` | 7 | Rejected R33 | App-owned command lines for dsh app bins: your app parses its own flags, --help, and exit … | README front-matter description and file inventory; sources not read |
| `packages/boot/config-editor` | 8 | Rejected R33 | Save active profile configuration and apply it through Loader. | README front-matter description and file inventory; sources not read |
| `packages/boot/hmr` | 24 | Rejected R33 | Reload plugin code and profile configuration through one coordinated queue. | README front-matter description and file inventory; sources not read |
| `packages/boot/plugin-manager` | 36 | Rejected R33 | Enable profile plugins and install, remove or select bundles from the Web sidebar or an ag… | README front-matter description and file inventory; sources not read |
| `packages/boot/plugin-market` | 23 | Rejected R33 | Host reader of the plugin market indexes a user configures, with installation status, comp… | README front-matter description and file inventory; sources not read |
| `packages/browser-use (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/browser-use/browser-use` | 8 | Rejected R29 | Browser-use provider registration for deployments that enable one browser backend at a tim… | README front-matter description and file inventory; sources not read |
| `packages/bundle (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/bundle/acp-app` | 9 | Rejected R33 | Automation-only ACP stdio application profile for users and maintainers launching persiste… | README front-matter description and file inventory; sources not read |
| `packages/bundle/base` | 9 | Rejected R33 | The shared dsh core: model access, tools, durable sessions, and safety defaults for every … | README front-matter description and file inventory; sources not read |
| `packages/bundle/headless` | 16 | Rejected R33 | One-shot task mode for dsh: run a single task from the command line and get the final answ… | README front-matter description and file inventory; sources not read |
| `packages/bundle/sdk-app` | 9 | Rejected R33 | SDK stdio application profile for users and maintainers launching a JSON-RPC harness runti… | README front-matter description and file inventory; sources not read |
| `packages/bundle/sdk-minimal` | 8 | Rejected R33 | Standalone SDK profile with a persistent shell, image reading, automatic context compactio… | README front-matter description and file inventory; sources not read |
| `packages/bundle/web-app` | 26 | Rejected R33 | The browser GUI for dsh: interactive chat, model and settings management, and session hist… | README front-matter description and file inventory; sources not read |
| `packages/client (family index files)` | 5 | Rejected R28 | - | directory listing and file inventory; sources not read |
| `packages/compaction (family index files)` | 3 | Rejected R4 | - | directory listing and file inventory; sources not read |
| `packages/compaction/command-compact` | 10 | Rejected R4 | The on-demand /compact command for interactive compositions: what it does, what you see, a… | README front-matter description and file inventory; sources not read |
| `packages/compaction/compaction` | 13 | Rejected R4 | Shared compaction contract for backend implementers and deployers: what conversation conde… | README front-matter description and file inventory; sources not read |
| `packages/compaction/compaction-basic` | 17 | Examined → R4, R6 | Automatic conversation condensation for deployments choosing, tuning, or debugging how old… | read in full: src/summarizer.ts, src/index.ts; config.ts/region.ts not read |
| `packages/compaction/compaction-image-offload` | 13 | Rejected R22 | The image offload executor for deployments composing compaction: what happens when an imag… | README front-matter description and file inventory; sources not read |
| `packages/compaction/compaction-tool-result-pruner` | 12 | Rejected R9 | Tool-output trimming for deployments composing compaction: choosing size limits or debuggi… | README front-matter description and file inventory; sources not read |
| `packages/computer-use (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/computer-use/computer-use` | 8 | Rejected R29 | Computer-use provider registration for deployments that enable one desktop driver at a tim… | README front-matter description and file inventory; sources not read |
| `packages/context (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/context/agent-instructions` | 15 | Rejected R29 | Workspace-instruction context for users and maintainers enabling, sizing, or debugging AGE… | README front-matter description and file inventory; sources not read |
| `packages/context/file-reference` | 9 | Rejected R29 | File-reference discovery and @file mention grammar for host-backed UIs, for users and main… | README front-matter description and file inventory; sources not read |
| `packages/context/file-reference-local` | 11 | Rejected R29 | Local-workspace @file completion provider for users and maintainers enabling, sizing, or d… | README front-matter description and file inventory; sources not read |
| `packages/context/harness-dev-context` | 7 | Rejected R29 | Model context for users and maintainers of the Web GUI that names the DeepSeek Harness che… | README front-matter description and file inventory; sources not read |
| `packages/context/session-reference` | 18 | Rejected R29 | Cross-session snapshot references and durable untrusted model context, for users and maint… | README front-matter description and file inventory; sources not read |
| `packages/context/time-context` | 17 | Examined → R11 | Per-step clock context with the current time, browser zone, and elapsed time, for users an… | read: src/index.ts lines 1-200 |
| `packages/context/tmux-context` | 7 | Rejected R29 | Opt-in per-turn tmux location context for users and maintainers enabling or tuning the age… | README front-matter description and file inventory; sources not read |
| `packages/core (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/core/agent` | 22 | Rejected R33 | The Agent handle, live registry, process-local initiator scope, and agent/* event vocabula… | README front-matter description and file inventory; sources not read |
| `packages/core/agent-default-model` | 10 | Rejected R33 | The deployment default model selection for users and maintainers choosing, configuring, or… | README front-matter description and file inventory; sources not read |
| `packages/core/agent-loop` | 43 | Examined → F1; R10 | The default agent driver for users and maintainers choosing, configuring, or debugging how… | read: src/agent.ts in full, src/index.ts lines 1-500; tool-calls.ts/inbox.ts/runtime-context.ts not read |
| `packages/core/agent-tool-presentation` | 9 | Rejected R33 | The agent-plane presentation selector for users and maintainers choosing, configuring, or … | README front-matter description and file inventory; sources not read |
| `packages/core/scope` | 10 | Rejected R33 | The scoped-registration library for plugin authors and maintainers building registries or … | README front-matter description and file inventory; sources not read |
| `packages/core/session` | 37 | Rejected R30 | The event-sourced session log and in-memory store for users and maintainers building, insp… | README front-matter description and file inventory; sources not read |
| `packages/core/system-prompt` | 11 | Rejected R3 | System-prompt assembly for users and maintainers adding prompt sections, variables, tool-s… | README front-matter description and file inventory; sources not read |
| `packages/core/tools` | 30 | Rejected R33 | The tool registry and execution pipeline for tool authors and maintainers registering, res… | README front-matter description and file inventory; sources not read |
| `packages/credentials (family index files)` | 3 | Rejected R31 | - | directory listing and file inventory; sources not read |
| `packages/credentials/authorization` | 11 | Rejected R31 | The authorization flow registry for users and maintainers who obtain credentials that conf… | README front-matter description and file inventory; sources not read |
| `packages/credentials/credentials` | 9 | Rejected R31 | The credential seam for users and maintainers resolving, describing, or storing credential… | README front-matter description and file inventory; sources not read |
| `packages/credentials/credentials-local` | 14 | Rejected R31 | The file-backed credentials provider for users and maintainers choosing, configuring, or d… | README front-matter description and file inventory; sources not read |
| `packages/credentials/deepseek-account` | 10 | Rejected R31 | Account consumers read stored login state, start or cancel a browser login, and sign out w… | README front-matter description and file inventory; sources not read |
| `packages/credentials/deepseek-account-platform` | 19 | Rejected R31 | Sign in through the system browser and keep the account credential in the existing local c… | README front-matter description and file inventory; sources not read |
| `packages/deliverables (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/deliverables/tool-present` | 11 | Rejected R29 | Declare accessible files as deliverables with present; configuration, Session ownership, a… | README front-matter description and file inventory; sources not read |
| `packages/deliverables/workspace-changes` | 24 | Rejected R29 | Summarize each top-level turn's changed files from git working-tree snapshots and whole-fi… | README front-matter description and file inventory; sources not read |
| `packages/document (family index files)` | 3 | Rejected R35 | - | directory listing and file inventory; sources not read |
| `packages/document/office-to-pdf` | 17 | Rejected R35 | Host Office conversion with the independently published LibreOffice kit. | README front-matter description and file inventory; sources not read |
| `packages/experimental (family index files)` | 4 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/experimental/agent-team` | 28 | Rejected R29 | Run named teammates with direct inbox messages and a durable shared task board in experime… | README front-matter description and file inventory; sources not read |
| `packages/experimental/agent-team-profile` | 11 | Rejected R29 | Enable team collaboration, tools, and the Web roster and task board with one experimental … | README front-matter description and file inventory; sources not read |
| `packages/experimental/api-speech-to-text` | 12 | Rejected R29 | Expose bounded transient transcription through the authenticated Web Remote. | README front-matter description and file inventory; sources not read |
| `packages/experimental/auto-review` | 12 | Rejected R29 | Add experimental per-call Auto review to a Web profile, using the current agent's model be… | README front-matter description and file inventory; sources not read |
| `packages/experimental/badge-skill-bundle` | 10 | Rejected R29 | Let agents add a “powered by dsh” badge to documents, pull requests, and other outputs. | README front-matter description and file inventory; sources not read |
| `packages/experimental/browser-use-chrome-devtools-mcp` | 10 | Rejected R29 | Operate Chromium through Chrome DevTools MCP with separate browser state for each live Ses… | README front-matter description and file inventory; sources not read |
| `packages/experimental/browser-use-playwright-mcp` | 10 | Rejected R29 | Operate Chromium through Playwright MCP with separate browser state for each live Session. | README front-matter description and file inventory; sources not read |
| `packages/experimental/browser-use-runtime` | 14 | Rejected R29 | Share per-Session browser ownership and MCP activation across experimental browser provide… | README front-matter description and file inventory; sources not read |
| `packages/experimental/browser-use-stagehand-native` | 26 | Rejected R29 | Control Chromium through Stagehand native browser operations and explicitly configured mod… | README front-matter description and file inventory; sources not read |
| `packages/experimental/claude-code-mods` | 62 | Rejected R29 | Experimental bridge that runs Claude Code mods as DSH plugins: their register(on, options)… | README front-matter description and file inventory; sources not read |
| `packages/experimental/client-ui-agent-team` | 17 | Rejected R28 | Use and debug the experimental Web Agent Teams roster, shared task board, and teammate nav… | README front-matter description and file inventory; sources not read |
| `packages/experimental/client-ui-claude-code-mods` | 15 | Rejected R28 | Web band above the prompt for Claude Code mods: draws each session's mod tree from the bri… | README front-matter description and file inventory; sources not read |
| `packages/experimental/client-ui-cot-translation` | 28 | Rejected R28 | Machine-translate expanded reasoning while retaining the original text and saved results. | README front-matter description and file inventory; sources not read |
| `packages/experimental/client-ui-voice-input` | 33 | Rejected R28 | Record speech and insert reviewable transcripts into the conversation draft. | README front-matter description and file inventory; sources not read |
| `packages/experimental/computer-use-cua-driver-mcp` | 12 | Rejected R29 | Configure experimental local computer use with an installed Cua Driver MCP executable and … | README front-matter description and file inventory; sources not read |
| `packages/experimental/computer-use-cua-driver-native` | 13 | Rejected R29 | Run Cua Driver computer-use tools from its native npm SDK, with durable screenshots and ex… | README front-matter description and file inventory; sources not read |
| `packages/experimental/cot-translation-bundle` | 11 | Rejected R29 | Enable machine translation of displayed reasoning from the Plugins page. | README front-matter description and file inventory; sources not read |
| `packages/experimental/cua` | 21 | Rejected R29 | Reuse Computer Use application and window objects with authorized, logged platform operati… | README front-matter description and file inventory; sources not read |
| `packages/experimental/cua-macos` | 91 | Rejected R29 | Inspect and operate native macOS applications through scoped app and window objects. | README front-matter description and file inventory; sources not read |
| `packages/experimental/hook-protocol` | 19 | Rejected R29 | The shared hook rules behind the Claude Code and Codex bridges — what a hook can do and wh… | README front-matter description and file inventory; sources not read |
| `packages/experimental/hooks-claude-code` | 14 | Rejected R29 | Run your existing Claude Code hooks.json or settings hook config during agent runs — block… | README front-matter description and file inventory; sources not read |
| `packages/experimental/hooks-codex` | 13 | Rejected R29 | Run your existing Codex hooks.json hook config during agent runs — block prompts and tools… | README front-matter description and file inventory; sources not read |
| `packages/experimental/inspector` | 212 | Rejected R29 | Experimental Chrome DevTools inspection for Host and browser Client Cordis runtimes, inclu… | README front-matter description and file inventory; sources not read |
| `packages/experimental/inspector-profile` | 11 | Rejected R29 | Optional Web profile layer for raw Session logs and Chat node inspection. | README front-matter description and file inventory; sources not read |
| `packages/experimental/plugin-market-bundle` | 11 | Rejected R29 | Enable experimental custom plugin markets from the plugin manager. | README front-matter description and file inventory; sources not read |
| `packages/experimental/ptc-runtime-python` | 19 | Rejected R33 | Run Python model code in fresh CPython processes under the shared filesystem sandbox, with… | README front-matter description and file inventory; sources not read |
| `packages/experimental/ralph-bundle` | 10 | Rejected R29 | Run explicitly requested repeated work with fresh agents. | README front-matter description and file inventory; sources not read |
| `packages/experimental/session-inspector` | 66 | Rejected R29 | Virtualized raw Session log and Chat group/node tables with streamed delta rows, paginatio… | README front-matter description and file inventory; sources not read |
| `packages/experimental/session-search` | 10 | Rejected R29 | Give Agents tools to search and read earlier sessions from the current workspace. | README front-matter description and file inventory; sources not read |
| `packages/experimental/session-title-all-prompts-llm` | 7 | Rejected R19 | All-messages LLM session-title provider for users and maintainers choosing a title strateg… | README front-matter description and file inventory; sources not read |
| `packages/experimental/session-titles-bundle` | 10 | Rejected R19 | Refresh session titles as new human prompts arrive. | README front-matter description and file inventory; sources not read |
| `packages/experimental/skill-badge` | 12 | Rejected R29 | The bundled 'powered by dsh' badge skill for users and maintainers enabling, using, or deb… | README front-matter description and file inventory; sources not read |
| `packages/experimental/speech-to-text` | 14 | Rejected R29 | Named experimental transcription providers and cancellation ownership. | README front-matter description and file inventory; sources not read |
| `packages/experimental/speech-to-text-sensevoice` | 33 | Rejected R29 | Prepare and operate a local CPU SenseVoice worker on demand. | README front-matter description and file inventory; sources not read |
| `packages/experimental/terminal-bundle` | 10 | Rejected R29 | Keep shell processes alive across tool calls. | README front-matter description and file inventory; sources not read |
| `packages/experimental/tool-agent-team` | 9 | Rejected R29 | Nine tools that let the model create, message, and coordinate teammates, for compositions … | README front-matter description and file inventory; sources not read |
| `packages/experimental/tool-ralph` | 10 | Rejected R29 | The model-facing ralph tool: a fixed foreground fresh-agent loop toward one immutable obje… | README front-matter description and file inventory; sources not read |
| `packages/experimental/tool-session-query` | 13 | Rejected R29 | Workspace-authorized model-facing session history tools for agent developers and maintaine… | README front-matter description and file inventory; sources not read |
| `packages/experimental/tool-terminal` | 11 | Rejected R29 | Six model-facing persistent terminal tools with owner isolation, bounded results, and opti… | README front-matter description and file inventory; sources not read |
| `packages/experimental/tool-worktree` | 11 | Rejected R29 | Model tool that creates a new local Git worktree and changes the current Session directory… | README front-matter description and file inventory; sources not read |
| `packages/experimental/translator` | 23 | Rejected R29 | Machine translation through anonymous endpoints or optional native Flash, with reusable Se… | README front-matter description and file inventory; sources not read |
| `packages/experimental/voice-input-bundle` | 11 | Rejected R29 | Enable experimental speech input from the plugin manager. | README front-matter description and file inventory; sources not read |
| `packages/experimental/webhook` | 12 | Rejected R29 | Webhook rule runtime for maintainers registering trusted external-event policies that crea… | README front-matter description and file inventory; sources not read |
| `packages/experimental/webhook-github` | 15 | Rejected R29 | Signed GitHub webhook adapter for deployments routing authenticated JSON events into the w… | README front-matter description and file inventory; sources not read |
| `packages/experimental/webworker-packer` | 21 | Rejected R29 | Browser-worker VFS image packaging for maintainers building or debugging the experimental … | README front-matter description and file inventory; sources not read |
| `packages/experimental/webworker-runtime` | 153 | Rejected R29 | Browser-worker harness hosting for maintainers building or debugging the experimental Web … | README front-matter description and file inventory; sources not read |
| `packages/experimental/worktree` | 13 | Rejected R29 | Create and enter a retained Git worktree under the calling Session file policy. | README front-matter description and file inventory; sources not read |
| `packages/extensions (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/extensions/cordis-client-runner` | 26 | Rejected R33 | Browser half of dynamic Cordis packages for users and maintainers choosing, composing, or … | README front-matter description and file inventory; sources not read |
| `packages/extensions/cordis-host-runner` | 21 | Rejected R33 | Host half of dynamic Cordis packages for agents and maintainers choosing, composing, or de… | README front-matter description and file inventory; sources not read |
| `packages/extensions/tool-cordis` | 18 | Rejected R33 | Read-only runtime API discovery for agents developing and configuring installed Harness pl… | README front-matter description and file inventory; sources not read |
| `packages/extensions/ui-cordis` | 31 | Rejected R28 | Historical Cordis cards and controls for process-local runner definitions. | README front-matter description and file inventory; sources not read |
| `packages/feedback (family index files)` | 3 | Rejected R32 | - | directory listing and file inventory; sources not read |
| `packages/feedback/command-feedback` | 11 | Rejected R32 | Session feedback: the `/feedback` command, the `sessionFeedback` Host Remote behind the We… | README front-matter description and file inventory; sources not read |
| `packages/feedback/message-feedback` | 12 | Rejected R32 | Canonical Session-log ratings, categories, and notes for finalized assistant messages. | README front-matter description and file inventory; sources not read |
| `packages/fs (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/fs/fs` | 8 | Rejected R29 | The ctx.fs filesystem service contract for deployments choosing or mounting a filesystem b… | README front-matter description and file inventory; sources not read |
| `packages/fs/fs-local` | 12 | Rejected R29 | The host-filesystem backend for ctx.fs for deployments and maintainers choosing or debuggi… | README front-matter description and file inventory; sources not read |
| `packages/fs/fs-observation-policy` | 10 | Rejected R29 | The read-before-edit filesystem policy plugin for deployments and maintainers choosing or … | README front-matter description and file inventory; sources not read |
| `packages/fs/fs-sandbox` | 11 | Rejected R29 | The sandbox-enforcing ctx.fs backend for deployments and maintainers confining model file … | README front-matter description and file inventory; sources not read |
| `packages/fs/tool-fs` | 27 | Rejected R29 | The model-facing read, read_image, write, and edit tools for users and maintainers composi… | README front-matter description and file inventory; sources not read |
| `packages/fs/tool-fs-search` | 20 | Rejected R29 | The model-facing glob and grep discovery tools for users and maintainers composing or debu… | README front-matter description and file inventory; sources not read |
| `packages/fs/tool-str-replace-editor` | 7 | Rejected R29 | The standalone str_replace_editor tool over ctx.fs for users and maintainers composing Cla… | README front-matter description and file inventory; sources not read |
| `packages/goal (family index files)` | 3 | Rejected R14 | - | directory listing and file inventory; sources not read |
| `packages/goal/command-goal` | 9 | Rejected R14 | The human-facing /goal slash command for users and maintainers choosing, composing, or deb… | README front-matter description and file inventory; sources not read |
| `packages/goal/goal` | 19 | Rejected R14 | The persisted same-session goal service for users and maintainers choosing, configuring, o… | README front-matter description and file inventory; sources not read |
| `packages/goal/goal-round-driver` | 11 | Rejected R14 | The same-session continuation driver for users and maintainers choosing, composing, or deb… | README front-matter description and file inventory; sources not read |
| `packages/goal/tool-goal` | 11 | Rejected R14 | The model-facing goal tools for users and maintainers choosing, composing, or debugging ge… | README front-matter description and file inventory; sources not read |
| `packages/guard (family index files)` | 3 | Rejected R7 | - | directory listing and file inventory; sources not read |
| `packages/guard/repeat-tool-reminder` | 9 | Examined → R7 | Advisory loop-hygiene guard that nudges the model out of identical tool-call loops, for us… | read: src/index.ts lines 1-200 (of 240) |
| `packages/guard/timeout-policy` | 9 | Examined → R7 | Cooperative time limit for cancellation-aware tool calls, mapping a settled timeout to a c… | src listed (81 lines); README description only |
| `packages/host (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/host/directory-picker` | 8 | Rejected R28 | Workspace-directory picking seam for the web GUI host: the service contract, capability vo… | README front-matter description and file inventory; sources not read |
| `packages/host/directory-picker-auto` | 12 | Rejected R28 | Adaptive chooser of the directory-picker seam: resolves the web GUI host's situation once … | README front-matter description and file inventory; sources not read |
| `packages/host/directory-picker-browse` | 10 | Rejected R28 | In-app browsing backend of the directory-picker seam: one-level directory listing and chil… | README front-matter description and file inventory; sources not read |
| `packages/host/directory-picker-native` | 21 | Rejected R28 | Native-OS-chooser backend of the directory-picker seam: opens one platform chooser per pic… | README front-matter description and file inventory; sources not read |
| `packages/host/frontend-static` | 7 | Rejected R28 | SPA dist server for the Web shell: claims the webserver fallback seat and serves the built… | README front-matter description and file inventory; sources not read |
| `packages/host/open-in-app` | 18 | Rejected R28 | Host half of open-in-app: resolving installed editors, Git GUIs, terminals, and file manag… | README front-matter description and file inventory; sources not read |
| `packages/host/plugin-inventory` | 10 | Rejected R33 | Read-only projection of the current Cordis Loader plugin state with each agent preset's co… | README front-matter description and file inventory; sources not read |
| `packages/host/product-telemetry-otel` | 14 | Rejected R32 | Configure explicit product usage events, OTLP/HTTP routing, batching, and shutdown limits. | README front-matter description and file inventory; sources not read |
| `packages/host/webserver` | 11 | Rejected R28 | The web GUI host's HTTP server: named-route and upgrade registration, an optional TLS list… | README front-matter description and file inventory; sources not read |
| `packages/identity (family index files)` | 3 | Rejected R31 | - | directory listing and file inventory; sources not read |
| `packages/identity/anonymous-user-id` | 7 | Rejected R31 | Anonymous per-harness-home identity for users and maintainers tracing how telemetry, feedb… | README front-matter description and file inventory; sources not read |
| `packages/interaction (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/interaction/commands` | 11 | Rejected R29 | Human slash-command registry for interactive UIs: plugin-owned commands that run directly … | README front-matter description and file inventory; sources not read |
| `packages/interaction/permission-presets` | 12 | Rejected R29 | User-facing permission presets for users and maintainers choosing, configuring, or debuggi… | README front-matter description and file inventory; sources not read |
| `packages/interaction/tool-ask-user` | 10 | Rejected R29 | The model-facing ask_user_question tool over the user-questions seam, for users and mainta… | README front-matter description and file inventory; sources not read |
| `packages/interaction/user-approval` | 11 | Rejected R29 | Channel-neutral one-shot approval seam for users and maintainers composing answerers, sett… | README front-matter description and file inventory; sources not read |
| `packages/interaction/user-questions` | 14 | Rejected R29 | Waterfall-based question and answer service for tools, permission plugins, local answerers… | README front-matter description and file inventory; sources not read |
| `packages/jobs (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/jobs/jobs` | 12 | Rejected R29 | The background-job registry contract for users and maintainers composing, implementing, or… | README front-matter description and file inventory; sources not read |
| `packages/jobs/jobs-local` | 16 | Rejected R29 | The process-local background-job registry for users and maintainers composing, sizing, or … | README front-matter description and file inventory; sources not read |
| `packages/jobs/tool-jobs` | 10 | Rejected R29 | The model-facing background-job controls for users and maintainers choosing, configuring, … | README front-matter description and file inventory; sources not read |
| `packages/llm (family index files)` | 3 | Rejected R21, R22, R36 | - | directory listing and file inventory; sources not read |
| `packages/llm/deepseek-llm-api-extensions` | 10 | Examined → R21 | Official DeepSeek request-extension registry for provider plugins contributing lifecycle-o… | docs/deepseek-llm-api-wire-extensions.md read in full; src not read |
| `packages/llm/llm` | 32 | Examined → F1, F2; R6, R23 | The provider-neutral model-call service for users and maintainers streaming requests, regi… | read in full: src/error.ts, src/retry-policy.ts; docs/subsystems/llm-streaming.md read in full; other src by name only |
| `packages/llm/llm-deepseek` | 57 | Examined → F1, F2; R1, R2, R22 | Configure DeepSeek Messages, reasoning, and image input. | read in full: README.md, src/serialize.ts, src/adapter.ts, src/translate.ts, src/transport.ts; other src files by name only |
| `packages/llm/llm-deepseek-account` | 18 | Rejected R31 | DeepSeek account authentication, model listing, and model gating. | README front-matter description and file inventory; sources not read |
| `packages/llm/llm-deepseek-api-key` | 10 | Rejected R31 | DeepSeek api-key authentication and model discovery. | README front-matter description and file inventory; sources not read |
| `packages/llm/llm-pi-ai` | 50 | Examined → F1; R6, R36 | The pi-ai-backed multi-provider adapter for users and maintainers routing the harness LLM … | read: src/stream.ts lines 1-200; remainder not read |
| `packages/llm/llm-retry` | 15 | Examined → R23 | The retry executor for users and maintainers configuring provider-routed model-request rec… | read in full: src/index.ts |
| `packages/llm/plugin-package-inventory-deepseek` | 11 | Rejected R21 | Active Loader package inventory metadata for deployments sending official DeepSeek request… | README front-matter description and file inventory; sources not read |
| `packages/llm/token-meter` | 23 | Examined → R5 | Replay-aware token and context-pressure measurement for users and maintainers sizing promp… | read in full: src/estimate.ts; README summary and usage section; remainder not read |
| `packages/lsp (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/lsp/lsp` | 9 | Rejected R29 | The LSP capability seam (ctx.lsp): provider selection by file extension, four normalized c… | README front-matter description and file inventory; sources not read |
| `packages/lsp/lsp-stdio` | 23 | Rejected R29 | The stdio language-server provider for ctx.lsp: configured server commands, extension mapp… | README front-matter description and file inventory; sources not read |
| `packages/lsp/tool-lsp` | 11 | Rejected R29 | The model-facing lsp tool: four read-only code-navigation operations with one-based UTF-16… | README front-matter description and file inventory; sources not read |
| `packages/mcp (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/mcp/mcp-client` | 26 | Rejected R29 | MCP client bridge for deployments and maintainers choosing, configuring, or debugging conn… | README front-matter description and file inventory; sources not read |
| `packages/mcp/mcp-resources` | 11 | Rejected R29 | Discover and read MCP resources on demand with shared tools, explicit server selection, an… | README front-matter description and file inventory; sources not read |
| `packages/plan (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/plan/plan-mode` | 13 | Rejected R29 | Plan mode for users and maintainers choosing, configuring, or debugging the per-agent plan… | README front-matter description and file inventory; sources not read |
| `packages/preset (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/preset/agent-preset` | 30 | Rejected R33 | Define an Agent’s child plugins in ordinary Cordis YAML. Declare several presets and let s… | README front-matter description and file inventory; sources not read |
| `packages/preset/agent-preset-registry` | 27 | Rejected R33 | Choose an Agent’s tools, prompt sections and skills through declarative presets. One proce… | README front-matter description and file inventory; sources not read |
| `packages/preset/persona` | 9 | Rejected R33 | The composable persona row presets mount to give one agent its own system-prompt persona, … | README front-matter description and file inventory; sources not read |
| `packages/ptc-runtime (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/ptc-runtime/ptc-runtime` | 9 | Rejected R29 | Abstract PTC execution seam (`ctx.ptcRuntime`) for users and maintainers composing, consum… | README front-matter description and file inventory; sources not read |
| `packages/ptc-runtime/ptc-runtime-node` | 47 | Rejected R29 | Run TypeScript programs in fresh Node processes with the session filesystem sandbox, manag… | README front-matter description and file inventory; sources not read |
| `packages/sandbox (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/sandbox/sandbox` | 13 | Rejected R29 | The process-sandbox service contract for users and maintainers composing, using, or extend… | README front-matter description and file inventory; sources not read |
| `packages/sandbox/sandbox-local` | 17 | Rejected R29 | Local per-platform sandbox backends for users and maintainers choosing, configuring, or de… | README front-matter description and file inventory; sources not read |
| `packages/sandbox/sandbox-policy` | 11 | Rejected R29 | The shared per-call sandbox policy resolver and current model context for users and mainta… | README front-matter description and file inventory; sources not read |
| `packages/sandbox/sandbox-windows-acl` | 37 | Rejected R29 | The Windows write-restriction sandbox backend for users and maintainers choosing, configur… | README front-matter description and file inventory; sources not read |
| `packages/schedule (family index files)` | 4 | Rejected R12 | - | directory listing and file inventory; sources not read |
| `packages/schedule/schedule` | 35 | Rejected R12 | Host-wide durable reminders and shared Session-bound task management. | README front-matter description and file inventory; sources not read |
| `packages/schedule/tool-schedule` | 8 | Rejected R12 | Preset-scoped reminder management tools (schedule_create, schedule_list, schedule_update, … | README front-matter description and file inventory; sources not read |
| `packages/sdk (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/sdk/client` | 17 | Rejected R33 | The TypeScript SDK client for callers that spawn a DeepSeek Harness runtime subprocess and… | README front-matter description and file inventory; sources not read |
| `packages/sdk/protocol` | 9 | Rejected R33 | The SDK wire protocol for client and server implementers: the newline-delimited JSON-RPC t… | README front-matter description and file inventory; sources not read |
| `packages/sdk/server` | 15 | Rejected R33 | The stdio JSON-RPC serving plugin for deployments that let out-of-process SDK clients open… | README front-matter description and file inventory; sources not read |
| `packages/session (family index files)` | 3 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `packages/session-query (family index files)` | 3 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `packages/session-query/session-log-export` | 28 | Rejected R30 | Web Session-log ZIP export: Host streaming, the authenticated download route, the Session … | README front-matter description and file inventory; sources not read |
| `packages/session-query/session-query` | 22 | Rejected R30 | The unified session-history query service for consumers and backend authors: exact reads, … | README front-matter description and file inventory; sources not read |
| `packages/session-query/session-query-sqlite` | 13 | Rejected R30 | The SQLite FTS5 full-text search backend for session history, for deployments and maintain… | README front-matter description and file inventory; sources not read |
| `packages/session/session-checkpoint-policy` | 11 | Rejected R30 | Semantic session durability checkpoints for users and maintainers deploying persisted agen… | README front-matter description and file inventory; sources not read |
| `packages/session/session-format` | 18 | Rejected R30 | Pure adjacent Session format planning, lossless JSON value checks, header-only migration, … | README front-matter description and file inventory; sources not read |
| `packages/session/session-format-catalog` | 17 | Rejected R30 | Build-static first-party Session format codec and adjacent migration assembly for persiste… | README front-matter description and file inventory; sources not read |
| `packages/session/session-format-v0-to-v1` | 21 | Rejected R30 | Frozen released-v0 Session header, event, and packed-row decoder with the identity convers… | README front-matter description and file inventory; sources not read |
| `packages/session/session-format-v1-to-v2` | 15 | Rejected R30 | Frozen released-v1 Session reader and cardinality-changing migration that embeds Assistant… | README front-matter description and file inventory; sources not read |
| `packages/session/session-format-v2-to-v3` | 21 | Rejected R30 | The complete V2-to-V3 Session conversion: system heads, audited references, PTC and preset… | README front-matter description and file inventory; sources not read |
| `packages/session/session-format-v3-to-v4` | 43 | Rejected R30 | Complete V3-to-V4 Session conversion and native admission: tool-role results, producer sou… | README front-matter description and file inventory; sources not read |
| `packages/session/session-log-deepseek` | 12 | Rejected R30 | Incremental canonical session-log upload for deployments enabling official DeepSeek reques… | README front-matter description and file inventory; sources not read |
| `packages/session/session-persistence` | 13 | Rejected R30 | The durable session-storage seam for users and maintainers choosing a persistence backend,… | README front-matter description and file inventory; sources not read |
| `packages/session/session-persistence-jsonl` | 47 | Rejected R30 | The shipped JSONL session-persistence backend for deployments and maintainers choosing, co… | README front-matter description and file inventory; sources not read |
| `packages/session/session-projection` | 10 | Rejected R30 | The session-projection registry for developers serving whole current values of log-derived… | README front-matter description and file inventory; sources not read |
| `packages/session/session-projection-cache` | 16 | Rejected R30 | The persisted session-projection cache for deployments and maintainers choosing, configuri… | README front-matter description and file inventory; sources not read |
| `packages/session/session-stats` | 13 | Rejected R30 | Whole-log conversation counts and wall times for clients and maintainers choosing, composi… | README front-matter description and file inventory; sources not read |
| `packages/session/session-telemetry` | 9 | Rejected R30 | Session-telemetry capture seam for deployments and backend authors choosing a reporting ba… | README front-matter description and file inventory; sources not read |
| `packages/session/session-telemetry-otel` | 14 | Rejected R30 | OpenTelemetry session-telemetry backend for deployments choosing a mode, configuring the e… | README front-matter description and file inventory; sources not read |
| `packages/session/session-title` | 17 | Examined → R19 | Log-backed session titles for users and maintainers choosing a title source, configuring t… | read in full: src/normalize.ts |
| `packages/session/session-title-first-prompt-llm` | 11 | Rejected R19 | First-message LLM session-title provider for users and maintainers choosing a title strate… | README front-matter description and file inventory; sources not read |
| `packages/session/session-title-llm` | 7 | Examined → R19 | Shared model-execution policy for session-title providers: route, bounds, cancellation, re… | read: src/index.ts lines 1-140 |
| `packages/session/session-turn-outline` | 13 | Rejected R30 | Whole-log turn outline for clients and maintainers composing or debugging the turnOutline … | README front-matter description and file inventory; sources not read |
| `packages/session/tool-working-directory` | 6 | Rejected R30 | Read the Session’s current directory or enter an existing directory with the same tool. Re… | README front-matter description and file inventory; sources not read |
| `packages/session/working-directory` | 8 | Rejected R30 | Change one Session’s working directory while existing processes retain theirs. The selecte… | README front-matter description and file inventory; sources not read |
| `packages/settings (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/settings/settings` | 19 | Examined → R20 | Inspect and edit live plugin configuration through Config-derived forms. | read in full: src/redact.ts |
| `packages/shell (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/shell/bash-local` | 8 | Rejected R29 | The default POSIX Bash executor for deployments and maintainers choosing, configuring, or … | README front-matter description and file inventory; sources not read |
| `packages/shell/bash-sandbox` | 17 | Rejected R29 | The sandbox-consuming Bash executor for deployments and maintainers choosing, configuring,… | README front-matter description and file inventory; sources not read |
| `packages/shell/pwsh-local` | 9 | Rejected R29 | The local PowerShell executor for deployments and maintainers choosing, configuring, or de… | README front-matter description and file inventory; sources not read |
| `packages/shell/pwsh-sandbox` | 12 | Rejected R29 | The sandbox-consuming PowerShell executor for deployments and maintainers choosing, config… | README front-matter description and file inventory; sources not read |
| `packages/shell/shell` | 10 | Rejected R29 | The shell executor seam for developers and maintainers choosing, composing, or implementin… | README front-matter description and file inventory; sources not read |
| `packages/shell/shell-env` | 9 | Rejected R29 | The managed DSH_* shell environment for users and maintainers choosing, configuring, or ex… | README front-matter description and file inventory; sources not read |
| `packages/shell/tool-bash` | 14 | Rejected R29 | The model-facing bash tool for users and maintainers choosing, configuring, or debugging o… | README front-matter description and file inventory; sources not read |
| `packages/shell/tool-bash-persistent` | 10 | Rejected R29 | The model-facing persistent bash tool for users and maintainers choosing, configuring, or … | README front-matter description and file inventory; sources not read |
| `packages/shell/tool-pwsh` | 17 | Rejected R29 | The model-facing pwsh tool for users and maintainers choosing, configuring, or debugging o… | README front-matter description and file inventory; sources not read |
| `packages/shell/tool-pwsh-persistent` | 12 | Rejected R29 | The model-facing persistent pwsh tool for users and maintainers choosing, configuring, or … | README front-matter description and file inventory; sources not read |
| `packages/skill (family index files)` | 3 | Rejected R13 | - | directory listing and file inventory; sources not read |
| `packages/skill/skill` | 9 | Rejected R13 | The skill provider registry for users and maintainers choosing, configuring, or debugging … | README front-matter description and file inventory; sources not read |
| `packages/skill/skill-filesystem` | 10 | Rejected R13 | The local filesystem skill provider for users and maintainers authoring local skills or co… | README front-matter description and file inventory; sources not read |
| `packages/skill/skill-office` | 23 | Rejected R13 | Progressive Office authoring and CLI operation skills for document workflows. | README front-matter description and file inventory; sources not read |
| `packages/skill/tool-skill` | 9 | Rejected R13 | The model-facing skill catalog and loader tool for users and maintainers understanding wha… | README front-matter description and file inventory; sources not read |
| `packages/skill/tool-workspace-dependencies` | 8 | Rejected R13 | The load_workspace_dependencies tool: absolute paths into a bundled Python, Node.js, and p… | README front-matter description and file inventory; sources not read |
| `packages/spill (family index files)` | 3 | Rejected R9 | - | directory listing and file inventory; sources not read |
| `packages/spill/spill` | 8 | Rejected R9 | The spill storage service: save oversized tool text or captured session references and ret… | README front-matter description and file inventory; sources not read |
| `packages/spill/spill-local` | 12 | Rejected R9 | The local filesystem spill backend: how spilled text is saved to private session-scoped fi… | README front-matter description and file inventory; sources not read |
| `packages/spill/spill-policy` | 16 | Rejected R9 | Tool-result retention with a shared text/image token budget and readable recovery files. | README front-matter description and file inventory; sources not read |
| `packages/ssh (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/ssh/fs-ssh` | 7 | Rejected R29 | Remote filesystem semantics for consumers sharing files with SSH subprocesses. | README front-matter description and file inventory; sources not read |
| `packages/ssh/sandbox-ssh` | 7 | Rejected R29 | Remote file-effect confinement for compositions using SSH filesystem and subprocess provid… | README front-matter description and file inventory; sources not read |
| `packages/ssh/ssh` | 35 | Rejected R29 | OpenSSH connection configuration and remote helper lifecycle for deployments composing POS… | README front-matter description and file inventory; sources not read |
| `packages/ssh/ssh-helper-runtime` | 11 | Rejected R29 | Build and verify SSH helper executables with an embedded Node runtime for Linux and macOS. | README front-matter description and file inventory; sources not read |
| `packages/ssh/subprocess-ssh` | 11 | Rejected R29 | Managed SSH subprocess and terminal behavior for Bash, LSP and Node runtime consumers. | README front-matter description and file inventory; sources not read |
| `packages/storage (family index files)` | 3 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `packages/storage/storage` | 13 | Rejected R30 | Storage hub (ctx.storage) for compositions and maintainers choosing, mounting, or debuggin… | README front-matter description and file inventory; sources not read |
| `packages/storage/storage-domain` | 14 | Rejected R30 | Domain data form (ctx.storageDomain) for hosts and maintainers choosing, mounting, or debu… | README front-matter description and file inventory; sources not read |
| `packages/storage/storage-json` | 13 | Rejected R30 | JSON storage backend for hosts and maintainers choosing, configuring, or debugging whole-u… | README front-matter description and file inventory; sources not read |
| `packages/storage/storage-sqlite` | 9 | Rejected R30 | SQLite storage backend for hosts and maintainers choosing, configuring, or debugging docum… | README front-matter description and file inventory; sources not read |
| `packages/subagent (family index files)` | 3 | Rejected R14 | - | directory listing and file inventory; sources not read |
| `packages/subagent/subagent` | 62 | Rejected R14 | The subagent delegation seam for users and maintainers choosing a provider backend, compos… | README front-matter description and file inventory; sources not read |
| `packages/subagent/subagent-acp` | 15 | Rejected R14 | The out-of-process ACP subagent backend for users and maintainers choosing a delegation pr… | README front-matter description and file inventory; sources not read |
| `packages/subagent/subagent-claude-code` | 20 | Rejected R14 | The one-shot Claude Code subagent provider for users and maintainers choosing a product ba… | README front-matter description and file inventory; sources not read |
| `packages/subagent/subagent-codex` | 23 | Rejected R14 | The one-shot Codex subagent provider for users and maintainers choosing a product backend,… | README front-matter description and file inventory; sources not read |
| `packages/subagent/subagent-dsh-sdk` | 17 | Rejected R14 | The out-of-process SDK subagent backend for users and maintainers choosing a delegation pr… | README front-matter description and file inventory; sources not read |
| `packages/subagent/subagent-fork-in-process` | 10 | Rejected R14 | In-process fork subagent backend for users and maintainers choosing, configuring, or debug… | README front-matter description and file inventory; sources not read |
| `packages/subagent/subagent-spawn-in-process` | 11 | Rejected R14 | In-process spawn subagent backend for users and maintainers choosing, configuring, or debu… | README front-matter description and file inventory; sources not read |
| `packages/subagent/tool-subagent` | 25 | Rejected R14 | Model-facing subagent delegation tool for users and maintainers configuring, composing, or… | README front-matter description and file inventory; sources not read |
| `packages/subagent/tool-subagent-control` | 15 | Rejected R14 | Global send_message, interrupt_agent, and list_agents tools for users and maintainers comp… | README front-matter description and file inventory; sources not read |
| `packages/subprocess (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/subprocess/subprocess` | 12 | Rejected R29 | The subprocess service (ctx.subprocess) for composition authors and capability consumers s… | README front-matter description and file inventory; sources not read |
| `packages/subprocess/subprocess-local` | 47 | Rejected R29 | The local host provider for the subprocess service: run OS-owned managed ranges and real t… | README front-matter description and file inventory; sources not read |
| `packages/subprocess/win32-process` | 20 | Rejected R29 | Low-level Win32 process primitives for maintainers implementing or debugging the Windows A… | README front-matter description and file inventory; sources not read |
| `packages/telemetry (family index files)` | 3 | Rejected R32 | - | directory listing and file inventory; sources not read |
| `packages/telemetry/otel` | 14 | Rejected R32 | Create independent OTLP reporting channels through the shared Cordis OTel service. | README front-matter description and file inventory; sources not read |
| `packages/terminal (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/terminal/terminal` | 10 | Rejected R29 | Persistent terminal sessions for deployments and consumers choosing, composing, or extendi… | README front-matter description and file inventory; sources not read |
| `packages/terminal/terminal-bash` | 17 | Rejected R29 | The shipped shell backend for persistent terminal sessions: interactive bash or pwsh under… | README front-matter description and file inventory; sources not read |
| `packages/test-support (family index files)` | 3 | Rejected R26 | - | directory listing and file inventory; sources not read |
| `packages/test-support/agent-loop-testkit` | 9 | Rejected R26 | Prerequisite mounting, production AgentLoop drivers, and explicit Inbox stubs for agent-lo… | README front-matter description and file inventory; sources not read |
| `packages/test-support/client-runtime` | 37 | Rejected R26 | jsdom slot test runtime for browser feature specs, for test authors exercising slots, stor… | README front-matter description and file inventory; sources not read |
| `packages/test-support/llm-mock-server` | 11 | Examined → R26 | Scriptable Messages-compatible fault server for testing LLM adapters and recovery policy w… | README head read |
| `packages/test-support/llm-replay` | 9 | Rejected R26 | Keyless LLM replay plugin for snapshot tests, for test authors booting the real agent agai… | README front-matter description and file inventory; sources not read |
| `packages/test-support/loader-smoke` | 16 | Rejected R26 | Shared subprocess and direct-agent harness for keyless example smoke tests, for test autho… | README front-matter description and file inventory; sources not read |
| `packages/test-support/remote-mock` | 16 | Rejected R26 | Endpoint-named mock for Typert Remote traffic: a table of unary answers and stream scripts… | README front-matter description and file inventory; sources not read |
| `packages/test-support/session-snapshot` | 112 | Rejected R30 | Session-log snapshot support for keyless profile tests: manifests, identity redaction, nor… | README front-matter description and file inventory; sources not read |
| `packages/todo (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/todo/tool-todo` | 14 | Rejected R29 | The model-facing todo_write tool over the DeepSeek Harness session log: whole-list replace… | README front-matter description and file inventory; sources not read |
| `packages/typert (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/typert/generator` | 61 | Rejected R33 | The build-time Typert generator: source type analysis, compiler-independent models, and ar… | README front-matter description and file inventory; sources not read |
| `packages/typert/loader` | 10 | Rejected R33 | Loader integration for generated Typert artifacts: how mounted packages automatically cont… | README front-matter description and file inventory; sources not read |
| `packages/typert/protocol` | 19 | Rejected R33 | The shared Typert Remote protocol: decorators, wire descriptors, codecs, and provider cont… | README front-matter description and file inventory; sources not read |
| `packages/typert/registry` | 13 | Rejected R33 | The runtime Typert registry: stores generated package reflection, lazy Zod schema factorie… | README front-matter description and file inventory; sources not read |
| `packages/util (family index files)` | 3 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `packages/util/atomic-write` | 7 | Rejected R33 | Atomic file replacement and cross-process writer locking for packages that must never leav… | README front-matter description and file inventory; sources not read |
| `packages/util/brand` | 7 | Rejected R33 | Nominal string and number types with stateless constructors for packages that own confusab… | README front-matter description and file inventory; sources not read |
| `packages/util/chunked-list` | 7 | Rejected R30 | Immutable append-only lists for projection state, with bounded append copying, insertion-o… | README front-matter description and file inventory; sources not read |
| `packages/util/code-language` | 7 | Rejected R33 | Single file-extension to syntax-highlighting language table shared by the Client code surf… | README front-matter description and file inventory; sources not read |
| `packages/util/crypto` | 7 | Rejected R33 | Cross-runtime UUID generation for maintainers replacing secure-context-only crypto.randomU… | README front-matter description and file inventory; sources not read |
| `packages/util/deque` | 8 | Rejected R30 | Circular deque for Host and browser packages that need amortized constant-time queue opera… | README front-matter description and file inventory; sources not read |
| `packages/util/home-paths` | 7 | Rejected R33 | Shared resolution of the DeepSeek Harness home and the shared agent configuration root, pl… | README front-matter description and file inventory; sources not read |
| `packages/util/http-proxy` | 11 | Rejected R33 | Outbound HTTP proxy support for the harness: how one policy resolved from the launch envir… | README front-matter description and file inventory; sources not read |
| `packages/util/launch-environment` | 7 | Rejected R33 | An immutable snapshot of this run's environment that remembers which layer supplied each v… | README front-matter description and file inventory; sources not read |
| `packages/util/lazy-require` | 8 | Rejected R33 | Caller-relative lazy loading for CommonJS-compatible Host dependencies whose initializatio… | README front-matter description and file inventory; sources not read |
| `packages/util/native-command` | 19 | Rejected R33 | Host-native command and path-opening utilities with shell-free execution, cancellation, de… | README front-matter description and file inventory; sources not read |
| `packages/util/output-retention` | 7 | Rejected R9 | Bounded model-facing output for tools that must cap how much context they return: item and… | README front-matter description and file inventory; sources not read |
| `packages/util/package-manifest` | 7 | Rejected R33 | Shared TypeScript declarations for package identity, runtime requirements, and DSH plugin … | README front-matter description and file inventory; sources not read |
| `packages/util/plugin-market-index` | 8 | Rejected R33 | Plugin market index format 1 validation and install arguments for DSH readers and index ge… | README front-matter description and file inventory; sources not read |
| `packages/util/time` | 7 | Rejected R33 | IANA time-zone validation and canonicalization for maintainers accepting a caller-reported… | README front-matter description and file inventory; sources not read |
| `packages/util/timeout` | 7 | Rejected R33 | Shared timeout arithmetic, deadline fusion, and timeout-versus-cancel classification for c… | README front-matter description and file inventory; sources not read |
| `packages/util/values` | 9 | Rejected R33 | Lossless JSON validation, detached snapshots, deep freezing, structural equality, and exha… | README front-matter description and file inventory; sources not read |
| `packages/util/workspace-path` | 10 | Rejected R33 | Browser-safe Workspace path helpers for joining relative paths, abbreviating POSIX homes, … | README front-matter description and file inventory; sources not read |
| `packages/web (family index files)` | 4 | Rejected R16, R17, R18 | - | directory listing and file inventory; sources not read |
| `packages/web/tool-web` | 16 | Examined → R7, R16 | The model-facing web tools (web_search, web_fetch) over ctx.web: how deployments enable, c… | read in full: src/search.ts, src/fetch.ts |
| `packages/web/web` | 10 | Rejected R17 | The web access service (ctx.web): how deployments and plugin authors search the web and fe… | README front-matter description and file inventory; sources not read |
| `packages/web/web-fetch-http` | 13 | Examined → F3; R17 | The anonymous public HTTP(S) fetch backend for ctx.web: how deployments mount bounded, saf… | read in full: src/network.ts, src/policy.ts; provider.ts not read |
| `packages/web/web-search-deepseek` | 15 | Examined → R18 | The DeepSeek-backed search provider for ctx.web: how deployments mount native DeepSeek web… | endpoint lines of src/provider.ts via search; README head read |
| `packages/web/web-search-exa` | 11 | Examined → R18 | The Exa-backed search provider for ctx.web: how deployments mount vendor-native web search… | endpoint lines of src/provider.ts via search |
| `packages/web/web-search-perplexity` | 11 | Examined → R18 | The Perplexity-backed search provider for ctx.web: how deployments mount OpenAI-compatible… | endpoint lines of src/provider.ts via search |
| `packages/workflow (family index files)` | 3 | Rejected R14 | - | directory listing and file inventory; sources not read |
| `packages/workflow/tool-workflow` | 11 | Rejected R14 | The model-facing workflow tool: run a JavaScript orchestration script that fans out subage… | README front-matter description and file inventory; sources not read |
| `packages/workflow/workflow` | 9 | Rejected R14 | The workflow orchestration capability: run a model-written script that fans out subagents,… | README front-matter description and file inventory; sources not read |
| `packages/workflow/workflow-ptc` | 28 | Rejected R14 | Run workflow orchestration through the shared sandboxed PTC Node process runtime, with wor… | README front-matter description and file inventory; sources not read |
| `packages/workspace (family index files)` | 3 | Rejected R29 | - | directory listing and file inventory; sources not read |
| `packages/workspace/workspace` | 13 | Rejected R29 | Workspace entity registry (ctx.workspaceRegistry) for hosts choosing, mounting, or debuggi… | README front-matter description and file inventory; sources not read |
| `patches` | 8 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `python/README.i18n.yaml` | 1 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `python/README.md` | 1 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `python/README.zh.md` | 1 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `python/development.i18n.yaml` | 1 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `python/development.md` | 1 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `python/development.zh.md` | 1 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `python/sdk` | 32 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `python/sdk-runtime` | 11 | Rejected R27 | - | directory listing and file inventory; sources not read |
| `root files` | 55 | Rejected R34 | - | directory listing and file inventory; sources not read |
| `scripts` | 413 | Rejected R34 | - | directory listing and file inventory; sources not read |
| `snapshots/AGENTS.md` | 1 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `snapshots/acp` | 66 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `snapshots/sdk` | 220 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `snapshots/session` | 1036 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `snapshots/web` | 353 | Rejected R30 | - | directory listing and file inventory; sources not read |
| `vendor/AGENTS.md` | 1 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/CLAUDE.md` | 1 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/README.md` | 1 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/cordis` | 14 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/cosmokit` | 11 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/group` | 5 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/hmr` | 6 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/include` | 5 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/loader` | 13 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/logger-console` | 8 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/schemastery` | 6 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `vendor/timer` | 7 | Rejected R33 | - | directory listing and file inventory; sources not read |
| `website` | 32 | Rejected R28 | - | directory listing and file inventory; sources not read |

### 3.5 Source units: documentation, notes, skills (4,612 files)

| Unit | Files | Classification | Description | Method |
|---|---:|---|---|---|
| `docs/subsystems` | 201 | Examined → R22, R3 | subsystem reference pages (English + zh + i18n sidecars) | read in full: `llm-streaming.md`; all English pages keyword-scanned with 15 term groups; remaining pages not read |
| `docs (top-level files)` | 69 | Rejected R33, R34 | architecture, glossary, module graph, config catalog, wire-extension reference | read in full: `deepseek-llm-api-wire-extensions.md`; others keyword-scanned; not read |
| `docs/persistence-changes` | 191 | Rejected R30 | session-format change records | keyword-scanned (English); not read |
| `docs/upgrade-guide` | 123 | Rejected R34 | upgrade guides | file names and keyword scan; not read |
| `docs/user` | 64 | Rejected R34 | end-user guides | file names and keyword scan; not read |
| `docs/cookbook` | 36 | Rejected R33 | plugin cookbook | file names and keyword scan; not read |
| `docs/cordis-tutorial` | 24 | Rejected R33 | framework tutorial | file names; not read |
| `docs/cordis-api` | 16 | Rejected R33 | framework API pages | file names; not read |
| `docs/defensive-patterns` | 18 | Examined → R34 | bug-class rules | read in full: `general.md`, `conversation-and-session.md`, `remote-and-api.md`; `client-components.md`, `package-surface.md`, `README.md` keyword-scanned; not read |
| `docs/postmortem` | 15 | Rejected R34 | four postmortems (ACP export, JS-expression tools, web feedback loop, Landlock notice) | file names and keyword scan; not read |
| `docs/i18n` | 9 | Rejected R34 | translation process | file names; not read |
| `.agents/notes/implemented` | 878 | Examined → F1, F2, R23, R37 | implemented decisions (294 English notes) | all 294 English titles reviewed; read in full: `bounded-llm-request-recovery`, `terminal-llm-stream-failures`, `cancelled-stream-prefix-finalize`; `in-history-system-prompt-replacement`, `tool-call-timeout-policy` not read; others keyword-scanned |
| `.agents/notes/proposed` | 126 | Rejected R4, R34 | proposals (42 English notes) | all 42 titles reviewed; keyword-scanned; not read |
| `.agents/notes/rejected` | 24 | Rejected R34 | declined proposals (8 English notes) | all 8 titles reviewed; keyword-scanned; not read |
| `.agents/notes/archived` | 2774 | Examined → F1, R1, R13 | sealed history (925 English notes) | all 925 English titles reviewed; read in full: `empty-model-response-is-retryable`, `pi-ai-transport-truncation-classification`, `max-tokens-turn-end-notice`, `max-token-replay-state-alignment`, `deepseek-reasoning-passback-every-turn`; `skill-invocation-policy` lines 1-40; not keyword-scanned; not read otherwise |
| `.agents/notes (top-level files)` | 4 | Rejected R34 | note-process README/AGENTS files | `README.md` read to line 80 |
| `.agents/skills/* (20 skills)` | 40 | Examined → R34 | repository agent skills (documentation, CI, review, UI, prose hygiene) | read in full: `dsh-trim-cot-leakage/SKILL.md`; other skill titles and descriptions only; not read |

### 3.6 Integrity check

Every one of the 16,225 tracked files of the source commit is assigned to exactly one unit in §3.4 and §3.5 (sum of the Files columns: 16,225). Additional methods applied across units: package README description of all 349 `package.json` packages; title review of all 1,269 English agent notes; keyword scan (15 term groups: prefix cache, reasoning effort, context window, retry, streaming, tokenizer, JSON/structured output, truncation, empty response, citation, Arabic/bidi/normalisation, injection, redaction, cost, compaction) over 1,042 English Markdown files outside archived notes and UI packages; term scan (stop/finish reason, max tokens, cache read, Retry-After, empty response, context window, normalisation, sanitise, redact, untrusted) over 1,215 non-test, non-UI `.ts`/`.mts`/`.py` source files, every hit of which maps to a unit in §3.4.
