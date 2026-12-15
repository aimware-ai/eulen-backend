# Evaluation: karpathy/llm-council

Source: https://github.com/karpathy/llm-council, commit `92e1fccb1bdcf1bab7221aa9ed90f9dc72529131` (2025-11-22, branch `master`, 5 commits). All source URLs below are pinned to that commit. Our project: `origin/main` at `6e97525fdd88f49730d69082d7fad23a363eec60`. Nothing was implemented; this file is the only change. Line numbers are per file. `ARCH` = `EULEN_BACKEND_ARCHITECTURE.md`, `UX` = `EULEN_UX_BLUEPRINT.md`.

Execution identifiers (`X1`…`X16`) refer to the checks defined in section 3.4.

---

## 1. Findings

Three findings. Each is an idea, written natively; no source code or package is taken. The source's own tree carries no licence (X13), which is independent of this, because nothing is ported.

### F1 — A running Council session reports each completed stage

| Field | Fact |
|---|---|
| Source | [`backend/main.py` L126–194](https://github.com/karpathy/llm-council/blob/92e1fccb1bdcf1bab7221aa9ed90f9dc72529131/backend/main.py#L126-L194): `send_message_stream` emits `stage1_start` (151), `stage1_complete` (153), `stage2_start` (156), `stage2_complete` (159), `stage3_start` (162), `stage3_complete` (164), `complete` (181). Consumer: `frontend/src/api.js` 76–114; per-stage state `frontend/src/App.jsx` 60–172; per-stage loading rows `frontend/src/components/ChatInterface.jsx` 75–106. |
| What is useful | A client receives each stage's result when that stage finishes, instead of only when the whole run ends. |
| Why | (a) The spec places "Council progress" on `/v1/events` (ARCH:453; docstring `eulen/chat/router.py:697`) and describes the Council view as one that "unfolds" showing the deliberation (UX:312–316). (b) `eulen/agent/council.py` `execute` publishes only `done` (362) or `error` (372–374) to the session's stream; `_record` (471–489) writes rows and publishes nothing; the one durable signal is `COUNCIL_READY` in `finally` (395–404). (c) No route reads the session's stream: `eulen/chat/router.py:634–662` resolves its id through `Generation → Message → Thread` (`_generation_in_view`, 608–631), and `eulen/agent/router.py` contains no stream route. (d) A session runs for minutes (`council.py:396–398`; `eulen/worker.py:185–190` records Councils holding a slot for twenty minutes). |
| How | One typed event per stage boundary, published after each of the three `_record` calls (`council.py:330–332`, `342–344`, `349–354`), carrying the stage and no model identity; delivered where the spec already places Council progress. `/v1/events` currently yields the `NotificationStream` rows recorded since `Last-Event-ID` and then ends (`chat/router.py:706–712`). |
| Proof | X14 on a 4-panelist session run through `jobs.run_council`: `GenerationStream.replay(session_id)` returned 1 event, kind `done`; a `GET /v1/council/sessions/{id}` issued from inside the first review call returned status `running` with 4 take rows (progress is observable by polling only). X16 after the run: `GET /v1/events` returned 1 frame, kind `notification`; `GET /v1/generations/{session_id}/stream` → 404; `GET /v1/council/sessions/{id}/stream` → 404. |
| References | ARCH:453, ARCH §32.27 (`SSE everywhere, with reattachable generation streams`, 2821), ARCH:2351 (Council routes), UX:312–316, `eulen/chat/streaming.py:66–215` (`EventKind`; its docstring: "Deliberately small. Each member is a distinct fact a client renders differently"). |
| Constraint check | ARCH §13.2 `[DECIDED]`: nothing names a model or architecture, so a stage event may carry stage and counts only. No `[OPEN]` item concerns Council progress. |
| Target | `eulen/agent/council.py:330–354` (stage boundaries) and `271–404` (`execute`); `eulen/chat/streaming.py` `EventKind` (66–215) and constructors (existing analogue: `research_progress`, 607–613); `eulen/chat/router.py:689–712` (`/v1/events`); ARCH:453. |
| Adoption type | Idea, native. |

### F2 — A student's Council sessions can be enumerated

| Field | Fact |
|---|---|
| Source | [`backend/main.py` L59–62](https://github.com/karpathy/llm-council/blob/92e1fccb1bdcf1bab7221aa9ed90f9dc72529131/backend/main.py#L59-L62) (`GET /api/conversations`, response model `ConversationMetadata` 37–42); `backend/storage.py` 81–107 (`list_conversations`: id, created_at, title, message count, newest first); `frontend/src/components/Sidebar.jsx` 4–41; `frontend/src/App.jsx` 25–32, 56–58. |
| What is useful | A newest-first list of past sessions from which one is opened. |
| Why | No route lists Council sessions. `eulen/agent/router.py` registers `POST /council/sessions` (284) and `GET /council/sessions/{session_id}` (325) only; ARCH:2351 lists exactly those two. The index `ix_council_sessions_user_id_created_at` on `(user_id, created_at)` (`eulen/agent/models.py:195`) has no query using it: every read of `CouncilSession` outside migrations is by primary key (`agent/router.py:317`, `346`; `workspace/exports.py:143`). A session id reaches a student through the start response (`agent/router.py:304–309`) or a `COUNCIL_READY` notification payload (`council.py:399–404`), which `GET /v1/notifications` returns. `council_sessions.question` is stored (`models.py:197`), so a list entry needs no generated label. |
| How | A read of the caller's sessions ordered by the existing `(user_id, created_at)` index, returning id, status, question, `created_at`, `finished_at`. |
| Proof | X16: `GET /v1/council/sessions` → 405. Repository search for consumers of `CouncilSession` (listed above). |
| References | ARCH §13.2 ("durable, reattachable and exportable", 1326); ARCH:2371 ("Every list endpoint distinguishes empty, not-entitled, and error"); ARCH:1972 (Council access goes dormant on downgrade, nothing is deleted). |
| Constraint check | No `[DECIDED]` or `[OPEN]` item concerns Council history. Fact bearing on the target: `start_council` checks the Council entitlement (`agent/router.py:288`); `get_council` (325–335) does not. |
| Target | `eulen/agent/router.py` beside 325–335; `eulen/agent/schemas.py` beside `CouncilResponse` (76–82); `eulen/agent/models.py:195` (existing index); ARCH:2351 (route table). |
| Adoption type | Idea, native. |

### F3 — Each take carries a stable position through persistence and the API

| Field | Fact |
|---|---|
| Source | [`backend/council.py` L49–56](https://github.com/karpathy/llm-council/blob/92e1fccb1bdcf1bab7221aa9ed90f9dc72529131/backend/council.py#L49-L56) (`labels`, `label_to_model`), 112 (returned), `backend/main.py` 105–122 and 157–159 (returned to the client as `metadata`); `frontend/src/components/Stage2.jsx` 5–15 (resolves label mentions inside raw review text), 63–65; `CLAUDE.md` 41 and 133 (the source records that this mapping is not persisted and is "only available in API responses"). |
| What is useful | Reviews quote the labels the reviewer was shown; the label → item mapping is delivered to the client so the quotes resolve; the source's own notes record that a mapping which is not persisted is lost on reload. |
| Why | Our review instruction labels the other takes `Take N`, N being the take's absolute position with the reviewer's own number skipped (`council.py:107–113`, `430–435`). The persisted row (`eulen/agent/models.py:218–253`) has no position field. The API row has `stage`, `agent_role`, `content`, `diagrams` only (`eulen/agent/schemas.py:65–72`). Rows are returned `ORDER BY created_at` (`agent/router.py:350–352`); `created_at` is a `now()` server default (`eulen/data/base.py:81–84`) and `_record` writes one stage's rows in one session (`council.py:471–489`). `agent_role` holds the full role sentence (`council.py:84–99`), not an index, and roles cycle by modulo (`council.py:125–126`) with `council_panelist_count` bounded only by `gt=0` (`config/base.py:1565`), so above 4 panelists one sentence labels several panelists. |
| How | Persist each panelist's position when its take and review rows are written, and return it on the API row, so a `Take N` reference in a review resolves without relying on row order or role text. |
| Proof | X15 on a 4-panelist session: 9 rows, 3 distinct `created_at` values (4 takes share one, 4 reviews share one, the synthesis has one); `agent_role` is 214–249 characters for take and review rows; each review's `agent_role` equals its panelist's take `agent_role`; API row keys are `agent_role`, `content`, `diagrams`, `stage`. |
| References | `council.py:107–113`, `407–443`; ARCH §13.2 (1326: persisted fields `stage`, `agent_role`, `content`, `generation_id`). |
| Constraint check | A position is not a model identity (ARCH §13.2 `[DECIDED]`). The change touches the schema layer (CLAUDE.md §8.7: critical change). |
| Target | `eulen/agent/council.py:407–443` (`_take`, `_review` return values) and `471–489` (`_record`); `eulen/agent/models.py:218–253` (`CouncilTake`); new Alembic revision after `0023` (`eulen/data/migrations/versions/0023_ingestion_closure.py:49–50`); `eulen/agent/schemas.py:65–72`; `eulen/agent/router.py:338–366`. |
| Adoption type | Idea, native. |

---

## 2. Rejected

Each item is closed. Citations are the proof.

| # | Source item (location) | Disposition and proof |
|---|---|---|
| R1 | Panel of different vendors' models through OpenRouter (`backend/config.py` 11–17, 22–23; `backend/openrouter.py` 8–53; `README.md` 5, 82–87) | **Conflicts `[DECIDED]`.** ARCH §13.2 step 2: "the same committed base model given different roles/framings, never different models" (1318; UX:728–733). ARCH:75, 170, 638: one model, no selector, no "powered by" line, DeepInfra serving DeepSeek-V4-Flash-0731 (`[DECIDED — §4.2.1]`). |
| R2 | Chairman as a separately designated model; chairman prompt that names each model (`config.py` 19–20; `council.py` 115–174, names at 132–139) | **Conflicts `[DECIDED]`.** ARCH §13.2 step 4: synthesis "in Eulen's own first-person voice" and "Nothing about how the underlying model works is ever named" (1320, 1324). Ours: `council.py:115–122`, docstring 31–36. |
| R3 | Peer ranking, parsed final ranking and aggregate average rank ("Street Cred") (`council.py` 35–112, 177–255; `Stage2.jsx` 73–96) | **Not proven useful.** (i) X8: `calculate_aggregate_rankings` over four complete rankings with every label mapped to one model identity (our `[DECIDED]` shape) returned one row, average rank 2.5, 16 votes; for any set of complete rankings over N labels that mean is (N+1)/2. (ii) The source's README and CLAUDE.md contain no measurement that ranking changes the final answer. (iii) No inference credential exists in the execution environment (X1 note), so an effect on synthesis could not be measured here. |
| R4 | Stage 2 prompt includes every response, the reviewer's own among them (`council.py` 59–62, 98); README claims otherwise (`README.md` 10) | **Conflicts `[DECIDED]`.** ARCH §13.2 step 3: each agent reviews "the *others'* answers (not its own)" (1319). X2: all four reviewers received one identical prompt containing all four answers, each reviewer's own included. Ours excludes the reviewer's take (`council.py:431–435`; baseline test `tests/eulen/agent/test_research_jobs.py:491` asserts it). |
| R5 | `FINAL RANKING:` parser and aggregate (`council.py` 177–208, 211–255) | Defective. X3 on eight inputs: `"FINAL RANKING: C > A > B"` → `[]`; a text mentioning the header earlier in prose then giving A, B under the real header → `['Response B']`; no header → every mention in prose order with repeats (`['Response B','Response A','Response A','Response C']`); a duplicate entry is accepted (`['Response A','Response A','Response B']`). X4: `calculate_aggregate_rankings` re-parses the ranking text (231–234) and never reads the `parsed_ranking` computed at 105–110; with text and `parsed_ranking` disagreeing the aggregate followed the text. |
| R6 | Continue with surviving responses when a call fails (`openrouter.py` 51–53; `council.py` 26, 103, 310–314) | **Conflicts `[DECIDED]`.** Row 42 of the decision log: "4 takes + cross-review + synthesis" (ARCH:2583). ARCH §20.5: a failure releases the reservation and fails honestly (2040–2042). The behaviour is asserted by `test_a_failed_review_fails_the_session_and_releases_its_hold` (`test_research_jobs.py:557`), which passes (X1). Transient failures are already retried in the client: 429, 5xx and failed connections (`eulen/inference/client.py:575–581`). |
| R7 | A failure string stored as the answer (`council.py` 164–169, 311–314; `main.py` 109–115) | **Conflicts spec.** X5: with the chairman call failing, `stage3_synthesize_final` returned a response whose text is "Error: Unable to generate final synthesis."; `main.py:110–115` persists `stage3_result` (traced). ARCH §26.3: "Errors are typed and honest" (2370); `EventKind.ERROR` docstring, "never a provider's own text" (`streaming.py:213–214`). |
| R8 | JSON-file persistence (`backend/storage.py`; `config.py` 25–26) | **Conflicts `[DECIDED]`.** Postgres with pgvector is the data layer (ARCH:163, §4.1:203–205). X7: `get_conversation_path` for the id `../../etc/passwd` resolved to `/etc/passwd.json` (`storage.py:16–18`). X6: `datetime.utcnow()` (`storage.py:35`) raises `DeprecationWarning` on Python 3.13.16. Metadata is not persisted (`CLAUDE.md` 41). Ours: `eulen/agent/models.py:182–253`. |
| R9 | Per-conversation title call, run beside stage 1 (`council.py` 258–293; `main.py` 99–102, 145–148, 166–170) | **Gain does not justify cost.** An auxiliary call is billed to the triggering action (ARCH:3329); `council_sessions.question` already holds the text a list needs (`models.py:197`; F2). Ours already has a stricter title cleaner for threads (`eulen/chat/titles.py:62–78`), and Council sessions carry no title column (`models.py:182–215`). |
| R10 | Model names substituted for labels in the UI (`Stage2.jsx` 5–15, 63–65, 80–86; `Stage1.jsx` 23, 29; `Stage3.jsx` 14) | **Conflicts `[DECIDED]`.** ARCH §13.2: no model identity anywhere (1324); ARCH:75: no "powered by" line anywhere in the product or API. All our panelists are one model. |
| R11 | The React/Vite frontend (`frontend/`) | **Not applicable.** Our repository has no frontend; the web client is a separate stage (ARCH:73). X10: `npm ci`, `eslint .` → 4 errors (`App.jsx` 15 and 21 `react-hooks/immutability`; `Sidebar.jsx` 1 unused `useState` and `useEffect`), `vite build` succeeds. X11: the stream-parsing loop (`api.js` 95–113) fed one event split across two chunks delivered `["PARSE-ERROR","complete"]` for two sent events. Ours reattaches by `Last-Event-ID` (`streaming.py:20–33`, `230–241`). |
| R12 | The streaming endpoint's mechanics (`main.py` 126–194) | **Conflicts spec.** The work is bound to the request generator (a closed connection ends it; the assistant message is saved only after stage 3, 172–178); the error event carries `str(e)` (185) against "never a provider's own text" (`streaming.py:213–214`); events have no ids and cannot be resumed. Ours runs as a durable worker job (`eulen/agent/jobs.py:59–73`) with resumable event ids. (Traced, not executed.) |
| R13 | OpenRouter client mechanics (`openrouter.py` 8–79) | A new `AsyncClient` per call, a fixed 120 s timeout, no retry, and `print` on error (53), which CLAUDE.md §8.5 forbids. `reasoning_details` is captured (48) and read nowhere in the source (search of `backend/`). Ours: pooled SDK client, retries, outer deadline (`eulen/inference/client.py:511–581`). |
| R14 | The source's Python dependencies (`pyproject.toml` 7–13; `uv.lock`) | **Already present.** X12: of 26 locked packages, 24 are in our lock (`fastapi` 0.121.3 vs ours 0.141.1, `httpx` 0.28.1 vs 0.28.1, `pydantic` 2.12.4 vs 2.13.4, `uvicorn` 0.38.0 vs 0.52.4, `python-dotenv` 1.2.1 vs 1.2.3). The two absent are `exceptiongroup` (a backport for Python below 3.11; ours requires `>=3.13,<3.14`, `pyproject.toml:5`) and the project itself. |
| R15 | The repository adopted as a package | **Not adoptable as is.** X13: no `LICENSE`, `COPYING` or `NOTICE` in the tree or in any of the 5 commits. `pyproject.toml` has no `[build-system]`. `README.md` 15: "I'm not going to support it in any way, it's provided here as is for other people's inspiration". |
| R16 | "Future Enhancement Ideas" (`CLAUDE.md` 135–142), item by item | *Configurable council/chairman via UI*: conflicts `[DECIDED]` single model, no selector (ARCH:75). *Streaming responses*: stage-level is F1; no token-level mechanism exists in the source. *Export to markdown/PDF*: present — Council export is wired (`eulen/workspace/exports.py:143`; UX:1304). *Model performance analytics over time*: one model (ARCH:75); no per-model axis exists. *Custom ranking criteria*: depends on ranking (R3). *Reasoning-model handling*: ours maps a per-session dial to the wire (`council.py:157–158`; ARCH §13.4, §9.5). |
| R17 | Source operating configuration: CORS allow-list (`main.py` 18–24), bind `0.0.0.0:8001` (197–199), `start.sh`, ports (`CLAUDE.md` 17, 117) | **Not applicable.** No route in `main.py` 53–194 carries any authentication or authorisation (read); ours uses verified identity (ARCH §5) and Railway deployment (`Procfile`, `railway.json`). |
| R18 | Anonymised labelling of the reviewed items; parallel fan-out per stage; persistence of every stage output; raw outputs inspectable per stage (`council.py` 21, 50–62, 98; `openrouter.py` 56–79; `storage.py` 130–156; `Stage1.jsx`, `Stage2.jsx`) | **Already implemented natively.** Takes are labelled `Take N` with no role or identity (`council.py:430–435`); each stage fans out with `asyncio.gather` (`council.py:322–341`) under admission (ARCH §20.2); every take, review and the synthesis is a stored row (`council.py:471–489`) and returned by `GET` (`agent/router.py:338–366`). The three-stage structure itself is cited as the origin of the design at UX:306 and UX:720. |

---

## 3. Coverage ledger

### 3.1 Examination environment

| Item | Value |
|---|---|
| Date | 2026-10-15 |
| Our commit | `6e97525fdd88f49730d69082d7fad23a363eec60` (`origin/main`, fetched at start and again before the branch was created) |
| Branch | `research/llm-council`, in a worktree created from `origin/main` |
| Python | 3.13.16 (declared `>=3.13,<3.14`, `pyproject.toml:5`; `.python-version` 3.13); dependencies from `uv sync --frozen` |
| Postgres | **Deviation:** 16.15 (Ubuntu) with pgvector built from tag `v0.8.1` (commit `778dacf20c07caf904557a88705142631818d8cb`); CI uses `pgvector/pgvector:pg18` (`.github/workflows/ci.yml:174`). PG18 was not reachable through the proxy (HTTP 403). |
| Redis | **Deviation:** 7.0.15; CI uses `redis:8-alpine`. |
| Source runtime | Source's own `uv.lock` on Python 3.13.16; Node v22.22.0, npm 10.9.4 for the frontend |
| Inference credential | None present in the environment; no live provider call was made |

### 3.2 Source units (every tracked file: 39)

Method for every row: read in full, line by line, unless stated otherwise.

| Unit | Lines | Classification |
|---|---|---|
| `backend/council.py` | 335 | F3 (49–56); R2, R3, R4, R5, R6, R7, R9, R18 |
| `backend/main.py` | 199 | F1 (126–194), F2 (59–62), F3 (105–122, 157–159); R7, R9, R12, R17 |
| `backend/openrouter.py` | 79 | R1, R6, R13, R18 |
| `backend/storage.py` | 172 | F2 (81–107); R8, R18 |
| `backend/config.py` | 26 | R1, R2, R8 |
| `backend/__init__.py` | 1 | No content of note |
| `main.py` (root) | 6 | Stub, prints a greeting; no function |
| `pyproject.toml` | 13 | R14, R15 |
| `.python-version` | 1 | Runtime `3.10`; source runs on our 3.13.16 (X2–X9) |
| `uv.lock` | 683 | Parsed by script, X12; R14 |
| `start.sh` | 31 | R17 |
| `.gitignore` | 20 | No content of note |
| `README.md` | 87 | R1, R4, R15; claims checked against code |
| `CLAUDE.md` (source's) | 166 | F3 (41, 133); R10, R16; line 146 names `test_openrouter.py`, which does not exist in the tree or in any of the 5 commits |
| `header.jpg` | 1024×506 image | Viewed; marketing art restating the README's three stages |
| `frontend/src/api.js` | 115 | F1 (consumer), R11 |
| `frontend/src/App.jsx` | 201 | F1, F2, R11 |
| `frontend/src/components/ChatInterface.jsx` | 145 | F1 (75–106), R11 |
| `frontend/src/components/Sidebar.jsx` | 43 | F2, R11 |
| `frontend/src/components/Stage1.jsx` | 36 | R10, R11 |
| `frontend/src/components/Stage2.jsx` | 99 | F3, R3, R10, R11 |
| `frontend/src/components/Stage3.jsx` | 22 | R10, R11 |
| `frontend/src/main.jsx`, `index.html`, `vite.config.js`, `eslint.config.js`, `package.json`, `.gitignore`, `README.md` (stock template text) | 10, 13, 7, 29, 28, 24, 16 | R11 (X10) |
| `frontend/src/index.css`, `App.css`, `components/ChatInterface.css`, `Sidebar.css`, `Stage1.css`, `Stage2.css`, `Stage3.css` | 98, 15, 163, 78, 65, 153, 25 | Styling only; R11 |
| `frontend/package-lock.json` | 3760 | Parsed by script: lockfileVersion 3, 283 entries; installed with `npm ci` (X10); R11 |
| `frontend/public/vite.svg`, `frontend/src/assets/react.svg` | — | Stock template assets (headers inspected, hashes recorded); R11 |
| Git history (5 commits) | — | Searched for deleted or renamed files and for licence files; none (X13) |

### 3.3 Our-project units examined

| Unit | Range | Method |
|---|---|---|
| `eulen/agent/council.py` | 1–500 | Read in full; executed (X1, X14, X15) |
| `eulen/agent/models.py` | 155–275 | Read; full file inventoried by grep |
| `eulen/agent/schemas.py` | 50–95 | Read |
| `eulen/agent/router.py` | 195–380 | Read; grepped for stream routes (none) |
| `eulen/agent/jobs.py` | 1–83 | Read in full |
| `eulen/agent/runtime.py` | 1–113 | Read in full |
| `eulen/chat/streaming.py` | 1–215, 535–680 | Read |
| `eulen/chat/router.py` | 600–713 | Read |
| `eulen/inference/metered.py` | 380–430, 560–720 | Read |
| `eulen/inference/client.py` | 500–600 | Read; retry grep |
| `eulen/chat/titles.py` | 1–80 | Read in full |
| `eulen/retention/copy.py` | 60–210 | Read |
| `eulen/workspace/exports.py` | 136–150 | Read |
| `eulen/data/base.py` | 60–95 | Read |
| `config/base.py` | 1560–1575 | Read |
| `eulen/worker.py` | 183–196, 1076–1100 | Read |
| `tests/eulen/agent/test_research_jobs.py` | 470–670 | Read; council tests executed (X1) |
| `tests/eulen/agent/conftest.py` | 1–330 | Read |
| `tests/conftest.py` | 1–260 | Read |
| `ARCH` | §1 legend (31–33), §3, §4.1, §7.5, §9, §13, §20.5, §26, §31 row 42, §32.27, §32.32, §33 | Read |
| `UX` | 295–325, 705–800, 855–870, 1296–1310, 1350–1362 | Read |
| `EULEN_REPO_RESEARCH_SYNTHESIS.md`, `doc/repo-research/*`, `EULEN_BLUEPRINT_AUDIT.md`, `doc/PERPLEXITY_RESEARCH.md`, `EULEN_UNIT_ECONOMICS.md` | Council-matching lines | Grepped for `council` and `karpathy`; the only citations of the source are UX:306 and UX:720 |
| `CLAUDE.md` (ours), `pyproject.toml` (1–12, 697–722), `.github/workflows/ci.yml` (170–192) | As stated | Read in the ranges given |
| Every tracked file not named above (1,912 tracked in the tree) | — | Listed by path only; **not read** |

### 3.4 Executions

| ID | What was run | Result |
|---|---|---|
| X1 | `uv sync --frozen`; `pytest tests/eulen/agent/test_research_jobs.py -k council` with Postgres and Redis (`DATABASE_URL`, `REDIS_URL` set) | 4 passed in 9.82 s. An environment scan for inference credentials (`deepinfra`, `inference_`, `openrouter`, `api_key`) found none. |
| X2 | Source `stage2_collect_rankings` with `query_models_parallel` replaced by a recorder | One identical prompt to 4 reviewers; each reviewer's own answer is in it |
| X3 | Source `parse_ranking_from_text` on 8 inputs | As listed in R5 |
| X4 | Source `calculate_aggregate_rankings` with `ranking` text and `parsed_ranking` disagreeing | Aggregate followed the text |
| X5 | Source `stage3_synthesize_final` and `run_full_council` with every model call returning `None` | Error strings returned as `response` values (R7); all-fail returns `([], [], {'model':'error',…}, {})` |
| X6 | Source `storage.create_conversation` under `warnings` capture, Python 3.13.16 | `DeprecationWarning` from `datetime.utcnow()` |
| X7 | Source `get_conversation_path("../../etc/passwd")`, normalised | `/etc/passwd.json` |
| X8 | Source `calculate_aggregate_rankings`, four complete rankings, one model identity for all labels | 1 row, 2.5, 16 votes |
| X9 | Source `stage2_collect_rankings` three times | Label → model mapping identical each time (no shuffling) |
| X10 | Source frontend: `npm ci`, `eslint .`, `vite build` | 4 lint errors (R11); build succeeded, 202 modules |
| X11 | Node 22 transcription of `api.js` 95–113 with one `data:` line split across two chunks | `["PARSE-ERROR","complete"]` |
| X12 | Script comparing source `uv.lock` to ours; `package-lock.json` parse | As in R14, R11 |
| X13 | `git ls-files` and `git log --all --diff-filter=A` for licence-named files in the source; `raw.githubusercontent.com/.../LICENSE` | None in tree or history; raw URL HTTP 404 |
| X14 | `jobs.run_council` on a 4-panelist session with the repo's agent fixtures; read `GenerationStream.replay`, `GET /v1/events`, and a mid-run `GET /v1/council/sessions/{id}` | As in F1 |
| X15 | Same run; SQL over `council_takes` and the API response | As in F3 |
| X16 | HTTP probes after a completed session: `GET /v1/council/sessions`, `GET /v1/generations/{session_id}/stream`, `GET /v1/council/sessions/{id}/stream`, `GET /v1/events`; and, in a separate run, `GET /v1/notifications` | 405, 404, 404, 200 with one `notification` frame; `GET /v1/notifications` → 200, payload carries `council_session_id` |

### 3.5 Unverified

| Item | Status |
|---|---|
| GitHub's licence metadata for the source | **Unverified.** The repository API was outside this session's scope; X13 covers the tree and history only. |
| Any effect of ranking, shuffling, or per-stage events on answer quality or student behaviour | **Unverified.** No inference credential; no live provider call. |
| Behaviour on Postgres 18 and Redis 8 | **Unverified.** Executions ran on the deviations in 3.1. |
| `main.py` 110–115 persisting the failure string (R7) and the request-bound generator behaviour (R12) | **Traced, not executed.** |
| Every tracked file of our repository not named in 3.3 | **Not read.** |

---

## 4. Disposition

Written after the three accepted findings were implemented on `worktree-council-progress-and-history` (2026-10-16, from `main` at `a764842`). §1–§3 are the examination and are left as they were; where the tree has moved since, this section says so rather than the earlier text being rewritten.

| Item | Outcome |
|---|---|
| F1 — a running session reports each stage | **Implemented.** Each stage boundary is announced on §7.5's per-student channel as it finishes, after that stage's rows are stored, carrying the session id and the stage and nothing about the calls behind it (`EventKind.COUNCIL_STAGE`; `eulen/agent/council.py`, `eulen/chat/streaming.py`). Never able to fail the session: an unreachable channel costs the event, not the deliberation. **Retired 2026-12-15** (ARCH §32.125): Council became a mode of Chat and its activity trail (`council_trail`) replaced `council_stage`. |
| F1 — the route that delivers it | **A defect in our own tree, found on the way and fixed.** `GET /v1/events` replayed what the channel held and closed, so a stage event could only reach a client on its next reconnect. It now follows live — everything since `Last-Event-ID`, then what arrives while the connection is open, keep-alives through the quiet stretches — and ends on a terminal event as a generation's stream does (`eulen/chat/router.py`; §7.5). |
| F2 — sessions can be enumerated | **Implemented.** `GET /v1/council/sessions`: the caller's own, ordered `(created_at, id)` descending over the existing `ix_council_sessions_user_id_created_at` index, cursor-paginated through `services/pagination.py`, returning id, question, status, `created_at` and `finished_at`. Deliberately not gated on the Council entitlement — §19.5 makes a downgrade dormant rather than destructive, and the single-session read has never been gated — so its empty state is an empty list rather than a refusal (§13.5). **Retired 2026-12-15** (ARCH §32.125): a past session is found in its thread. |
| F3 — a stable position | **Already persisted; now returned.** `council_takes.position`, the `(stage, position)` ordering and the resumed-call idempotency it buys were in place before this branch, and the read route already ordered by them; the response row now carries `position` as well, so a review's `Take N` resolves from the row that carries it rather than from list order or role text. |
| §1's premises that `main` had already closed | This examination's baseline is `6e97525` (an ancestor of `a764842`). Between them the agentic-boundary work mounted `GET /v1/council/sessions/{id}/stream` and the cancel route — so X16's `404`s no longer hold — made `agent_role` the panelist's label with migration 0026 rewriting stored rows, moved each stage's calls into a task group, and introduced `position`. §1's `Why` (b)–(d) for F1 and the R6/R7 notes describe the earlier tree. |
| The rejected items | Unchanged and still closed. In particular R9's rejection of an auxiliary title call is why F2's list returns the stored `question`: a list of one's own questions needs no generated label, and a session's deliberation stays the single-session read. |

