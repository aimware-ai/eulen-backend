# Eulen Provider Ladder — Architecture

**Ladder:** DeepSeek → DeepInfra → OpenRouter. **Document date:** 2026-10-11.

**Status: [OPEN] — a proposed specification awaiting a founder decision. It is neither adopted
nor built.** The modules it names — `inference/lanes.py`, `inference/health.py`,
`inference/ladder.py` and `inference/adapters/deepseek.py`, `adapters/deepinfra.py` and
`adapters/openrouter.py` — do not exist. The Module column of the component table below marks
each of them *not built*.

This document specifies the inference provider ladder: how every model call Eulen makes is
assigned to one of three provider lanes, admitted, executed, failed over, recovered, billed and
observed. It extends `EULEN_BACKEND_ARCHITECTURE.md` §9 (provider and wire contract), §18
(metering), §20 (saturation, queueing and priority) and §25 (observability). Every property those
sections state is preserved unless this document replaces it by name.

Notation: durations in seconds unless stated; "lane" is one provider endpoint; "attempt" is one
HTTP request to one lane; "call" is one logical model call (`InferenceRequest`), which consists
of one or more attempts; "turn" is one student turn, which consists of one or more calls.

---

## 1. Invariants

The ladder preserves these, unchanged:

| # | Invariant | Source |
|---|---|---|
| V1 | Load beyond available capacity queues; it is never refused because the system is busy. | §20.1 |
| V2 | A queued request emits exactly one bare `queued` event; no ETA, no position. | §20.3 |
| V3 | Priority (Max > Plus and Pro > Idle, with aging) changes queue position only. | §20.2, §32.59 |
| V4 | A provider failure ends the turn with `provider_unavailable`; the reservation is released; the student is charged nothing for the failed work. | §20.5, §18.5 |
| V5 | Every attempt the provider billed is recorded at its real price against the action that caused it. | §18.6, §18.9 |
| V6 | The §9.3 wire rules hold on every lane. | §9.3 |
| V7 | Text released to a student's event stream is never replaced by text from another attempt. | §7.5, §10.12 |

The ladder adds:

| # | Invariant |
|---|---|
| L1 | No lane ever has more Eulen attempts in flight than its pool capacity. |
| L2 | A call moves to another lane at most once, and only before its first released token. |
| L3 | Attempts beyond each call's first never exceed the global retry budget. |
| L4 | Every recorded attempt names the lane and provider that served it. |
| L5 | A request is never sent to a lane its data policy excludes. |

---

## 2. Topology

```
                          ┌─────────────────────────────────────────────┐
  api ──▶ ARQ ──▶ worker  │  MeteredInference                           │
                          │   └─ LadderRouter ─┬─ Lane 1  deepseek      │──▶ api.deepseek.com
                          │                    ├─ Lane 2  deepinfra     │──▶ api.deepinfra.com
                          │                    └─ Lane 3  openrouter    │──▶ openrouter.ai ─▶ upstreams
                          │   LadderAdmission (Redis)                   │
                          │    ├─ global waiter queue (§20.2 ordering)  │
                          │    ├─ global lease set                      │
                          │    └─ per-lane lease set / breaker / health │
                          └─────────────────────────────────────────────┘
```

Components:

| Component | Module | Replaces |
|---|---|---|
| `LaneSpec` | `eulen/inference/lanes.py` (not built) | — |
| `ProviderAdapter` (one per provider) | `eulen/inference/adapters/{deepseek,deepinfra,openrouter}.py` (not built) | the single serialisation path in `client.py` |
| `LaneClient` (one per lane) | `eulen/inference/client.py` | the single `InferenceClient` |
| `LadderAdmission` | `eulen/inference/admission.py` | `AdmissionController` (single semaphore, global breaker) |
| `LaneHealth` | `eulen/inference/health.py` (not built) | — |
| `LadderRouter` | `eulen/inference/ladder.py` (not built) | — |
| `RetryBudget` | `eulen/inference/ladder.py` (not built) | SDK-level retries |

`MeteredInference` keeps its public surface (`complete`, `stream`, `parse`, `embed`, `turn`,
`adopt`); every method routes through `LadderRouter`. Callers do not name a lane.

Embeddings, reranking and visual embeddings are not on the ladder: they run on their configured
endpoints exactly as today.

---

## 3. Lanes

### 3.1 Lane definition

```python
@dataclass(frozen=True)
class LaneSpec:
    name: LaneName                 # "deepseek" | "deepinfra" | "openrouter"
    slot: int                      # 1, 2, 3 — configured preference order
    provider: str                  # price-catalog provider key
    base_url: str
    credential: CredentialReference
    model: str                     # the lane's own model identifier
    service_tier: str              # price-catalog tier key
    pool_capacity: int             # L1 ceiling
    documented_ceiling: int | None # the provider's published concurrency limit
    jurisdiction: Jurisdiction     # §10
    adapter: ProviderAdapter
```

### 3.2 Configuration

Lanes are configured by slot, never by vendor name (§30.3). Vendor facts are code (§3.3).

| Variable | Slot 1 | Slot 2 | Slot 3 |
|---|---|---|---|
| `INFERENCE_LANE_{n}_PROVIDER` | `deepseek` | `deepinfra` | `openrouter` |
| `INFERENCE_LANE_{n}_BASE_URL` | `https://api.deepseek.com` | `https://api.deepinfra.com/v1/openai` | `https://openrouter.ai/api/v1` |
| `INFERENCE_LANE_{n}_API_KEY` | secret | secret | secret |
| `INFERENCE_LANE_{n}_MODEL` | provider model id | provider model id | `deepseek/<model slug>` |
| `INFERENCE_LANE_{n}_SERVICE_TIER` | `standard` | `standard` | `standard` |
| `INFERENCE_LANE_{n}_MAX_CONCURRENCY` | 600 | 180 | 80 |

| Variable | Default | Meaning |
|---|---|---|
| `INFERENCE_LADDER_GLOBAL_MAX_CONCURRENCY` | 300 | Total attempts in flight across all lanes (§5.1). |
| `INFERENCE_LADDER_CANARY_PERCENT` | `{"2": 3, "3": 2}` | New-thread canary share per non-primary slot (§9). |
| `INFERENCE_LADDER_STICKY_IDLE_SECONDS` | 1800 | Thread stickiness lifetime after the thread's last turn (§6). |
| `INFERENCE_LADDER_SPILL_WAIT_SECONDS` | 2.0 | Wait for the sticky lane before spilling (§7). |
| `INFERENCE_LADDER_RETRY_BUDGET_RATIO` | 0.10 | §11. |
| `INFERENCE_LADDER_RETRY_BUDGET_BURST` | 20 | §11. |

The existing `INFERENCE_BASE_URL`, `INFERENCE_API_KEY`, `INFERENCE_MODEL`, `INFERENCE_PROVIDER`
and `INFERENCE_MAX_CONCURRENCY` are removed. `INFERENCE_REQUEST_TIMEOUT_SECONDS` (1,200),
the rung's `INFERENCE_STREAM_DEADLINE_SECONDS_*` (1,600 / 2,400 / 3,200, with 1,800 as the
fallback) and `INFERENCE_ADMISSION_AGING_SECONDS` (30) apply to
every lane.

Startup validation (`config/base.py`, a model validator) refuses a configuration where:

- slots are not exactly 1..3 with distinct providers;
- `MAX_CONCURRENCY` exceeds the provider's `documented_ceiling`;
- `INFERENCE_LADDER_GLOBAL_MAX_CONCURRENCY` exceeds the sum of lane capacities;
- a lane's `(provider, model, service_tier)` has no price-catalog entry (§13.2).

### 3.3 Provider facts (code)

`eulen/inference/lanes.py`, `PROVIDER_FACTS`:

| Fact | deepseek | deepinfra | openrouter |
|---|---|---|---|
| `documented_ceiling` | 2,500 concurrent per account | 200 concurrent per model | `None` |
| `over_limit_signal` | HTTP 429 | HTTP 429 `Rate limited` | HTTP 429 |
| `queues_silently` | `True` — holds the connection with SSE `: keep-alive` comments (streaming) or empty lines (non-streaming) for up to 600 s before inference starts | `False` | `False` |
| `structured_mode` | `json_object` | `json_schema` | `json_schema` |
| `max_context_tokens` | 1,048,576 | 1,048,576 | from `max_prompt_tokens` of the selected upstream |
| `max_output_tokens` | 393,216 | 131,072 | from `max_completion_tokens` of the selected upstream |
| `jurisdiction` | `CN` | `US` | `UNSPECIFIED` |
| `peak_pricing` | weekdays 01:00–04:00 and 06:00–10:00 UTC, 2× | none | none |

---

## 4. Provider adapters

A `ProviderAdapter` converts one `InferenceRequest` into one HTTP request body and converts the
provider's response into Eulen's `StreamEvent`s / `Completion`. It is pure: no I/O, no state.

```python
class ProviderAdapter(Protocol):
    def body(self, request: InferenceRequest, lane: LaneSpec) -> dict[str, Any]: ...
    def effort(self, effort: ReasoningEffort) -> EffortServed: ...
    def structured(self, response_format: Mapping[str, Any]) -> StructuredPlan: ...
    def is_first_token(self, chunk: ChatCompletionChunk) -> bool: ...
    def served_by(self, response: Any) -> ServedBy: ...  # provider, upstream, model
```

### 4.1 Reasoning effort

| Eulen wire effort (§9.5 `LADDER`) | deepseek | deepinfra | openrouter |
|---|---|---|---|
| `low` | `thinking.type=enabled`, `reasoning_effort=low` | `reasoning_effort=low` | `reasoning.effort=low` |
| `medium` | `thinking.type=enabled`, `reasoning_effort=high` | `reasoning_effort=medium` | `reasoning.effort=medium` |
| `high` | `thinking.type=enabled`, `reasoning_effort=high` | `reasoning_effort=high` | `reasoning.effort=high` |
| `max` | `thinking.type=enabled`, `reasoning_effort=max` | `reasoning_effort=max` | `reasoning.effort=max` |

The effort actually sent is recorded as `effort_served` on every attempt (§13.1).

This table was written against the 2026-08-25 ladder, which mapped Eulen's dial one step above
its namesakes. Since 2026-11-07 the wire effort is the configured level itself — today `none`,
`low`, `high` and `max` — and `EULEN_BACKEND_ARCHITECTURE.md` §9.5 rules out sending one level as
another (§32.103). So the `medium` row is no longer a level Eulen sends, and an adapter that runs a
level as its neighbour is the aliasing §9.5 forbids; both are open with this proposal.

### 4.2 Structured output

| `structured_mode` | Path |
|---|---|
| `json_schema` | `StructuredOutput.parse` via `instructor` `Mode.JSON_SCHEMA`; on HTTP 400, the existing JSON-object retry. |
| `json_object` | `StructuredOutput._retry` directly: `response_format={"type":"json_object"}`, schema inlined in the trailing user message (§9.6). The `json_schema` attempt is not made. |

### 4.3 Parameter rules

| Rule | deepseek | deepinfra | openrouter |
|---|---|---|---|
| `temperature` | omitted when thinking is enabled | sent | sent |
| `stream_options.include_usage` | `true` | `true` | `true` |
| `usage` accounting object | — | — | `{"include": true}` |
| `reasoning_content` passback | sent whenever the turn carries tools; omitted otherwise | sent (§9.3) | sent |
| `max_tokens` | `min(Eulen cap, max_output_tokens)` | same | same |
| `X-Eulen-Purpose` header | sent | sent | sent |
| Non-streamed calls | issued as streamed requests and assembled into a `Completion` (§10.2) | non-streamed | non-streamed |

### 4.4 OpenRouter request profile

Every OpenRouter attempt carries:

```json
{
  "model": "<INFERENCE_LANE_3_MODEL>",
  "provider": {
    "ignore": ["deepseek", "deepinfra"],
    "allow_fallbacks": true,
    "data_collection": "deny",
    "require_parameters": true,
    "quantizations": ["fp8", "bf16", "fp16", "unknown"]
  },
  "max_price": {"prompt": "<ceiling>", "completion": "<ceiling>"},
  "usage": {"include": true}
}
```

- `ignore` removes the two providers that are already lanes 1 and 2, so lane 3 never shares their
  serving capacity or failure domain through OpenRouter's own routing.
- `quantizations` excludes `fp4` and `int4` upstreams.
- `max_price` is the catalogued lane-3 ceiling (§13.2); an upstream above it is not used.
- The upstream that served the attempt (`provider` field of the response) is recorded as
  `upstream_provider` (§13.1).

---

## 5. Admission

`LadderAdmission` replaces `AdmissionController`. All state is in Redis under
`eulen:adm:{namespace}:`; all decisions are made inside one Lua script per poll (§5.4).

### 5.1 Capacity

- Lane capacity: `pool_capacity` of the lane, scaled by the lane state's admission fraction
  (§8.2).
- Global capacity: `INFERENCE_LADDER_GLOBAL_MAX_CONCURRENCY`.
- An attempt is admitted only if both its lane and the global set have a free slot.

### 5.2 Keys

| Key | Type | Content |
|---|---|---|
| `…:waiting` | ZSET | waiter id → virtual deadline (§20.2, unchanged) |
| `…:seen` | ZSET | waiter id → last poll (stale-waiter reclaim, unchanged) |
| `…:global:leases` | ZSET | lease token → expiry |
| `…:lane:{lane}:leases` | ZSET | lease token → expiry |
| `…:lane:{lane}:breaker` | HASH | `state`, `epoch`, `opened_at`, `trips`, `trip_window_start`, `probes_in_flight`, `probe_successes`, `ramp_stage`, `ramp_entered_at` |
| `…:lane:{lane}:health:{bucket}` | HASH | 10 s counters (§8.1); TTL 900 s |
| `…:lane:{lane}:demoted` | STRING | demotion expiry (§8.5) |
| `…:retry_budget` | HASH | token bucket (§11) |

### 5.3 Leases

- Lease TTL: the attempt's stream deadline + 30 s — 3,230 s at the longest rung (`_max`) — for every
  attempt, streamed or not.
- A lease is released when the attempt ends (success, failure, cancellation, deadline). Expiry
  reclaims only leases of dead processes.
- A lease names its lane; it is held in both the global set and the lane set and released from
  both atomically.

### 5.4 Acquire

Input from the caller: `waiter`, `deadline` (virtual), `token`, `preference` (an ordered list of
eligible lanes, §7.1), `exclude` (lanes already tried for this call), `probe_eligible` (true for
the purposes in §8.4), `now`.

```
reclaim expired leases (global and every lane)
drop stale waiters
ZADD NX waiting waiter deadline; ZADD seen waiter now
rank := ZRANK waiting waiter
global_free := global_capacity - ZCARD global:leases
if rank >= global_free: return {granted: 0}
for lane in preference minus exclude:
    st := effective state of lane (OPEN → HALF_OPEN when cooldown elapsed)
    if st == OPEN: continue
    if st == HALF_OPEN:
        if not probe_eligible or probes_in_flight >= 3: continue
        probes_in_flight += 1; grant as probe
    lane_free := floor(pool_capacity × admission_fraction(st)) - ZCARD lane:leases
    if lane_free <= 0: continue
    grant on lane
on grant: ZREM waiting/seen waiter; ZADD global:leases and lane:leases token (now + 930 000 ms)
return {granted: 1, lane, probe: bool, state: st}
```

Rank is checked against global capacity, so the §20.2 priority order and aging decide *who* is
admitted next; the preference list decides *where*.

### 5.5 Queued event

A call emits `queued` (V2) the first time an acquire returns `granted: 0`, exactly as today. A
call that moves lanes (§10) does not emit a second `queued`.

---

## 6. Stickiness

### 6.1 Thread lane

`threads` gains:

| Column | Type | Meaning |
|---|---|---|
| `inference_lane` | `text`, nullable | lane that served the thread's most recent answer |
| `inference_lane_at` | `timestamptz`, nullable | when that answer finished |

A thread's sticky lane is `inference_lane` if `now - inference_lane_at <
INFERENCE_LADDER_STICKY_IDLE_SECONDS`, otherwise none. It is written when a turn's answer call
completes, with the lane that served the answer.

### 6.2 Turn lane

The first admitted call of a turn (normally the router call) fixes the **turn lane**. Every
later call of the same `MeteredTurn` (answer, citation regeneration, compaction) puts the turn
lane first in its preference list. A later call is admitted on another lane only through §7.2.

### 6.3 Non-turn work

| Work | Preference |
|---|---|
| Post-turn jobs (memory judge, title, memory embedding) | lanes in state `CLOSED`, ordered by free lane slots descending |
| Council (takes, reviews, synthesis) | the session's lane, fixed by its first admitted call, same as §6.2 |
| Deep Research | the run's lane, fixed by its first admitted call, same as §6.2 |
| Agent tasks, recaps (`PlatformWork`) | as post-turn jobs |

---

## 7. Lane selection and spillover

### 7.1 Eligibility

A lane is eligible for a call when all hold:

1. its jurisdiction is allowed by the call's data policy (§12);
2. its `max_context_tokens` ≥ the call's estimated prompt tokens + `max_tokens`;
3. its spend fuse is not tripped (§13.4);
4. its credential resolves;
5. (lane 3 only) the OpenRouter balance check passes (§13.5).

A call with no eligible lane fails with `ProviderError` (V4) without being queued.

### 7.2 Preference list

Built per call, eligible lanes only, duplicates removed, in this order:

1. the turn lane (§6.2), if one is fixed;
2. the thread's sticky lane (§6.1), if any;
3. the canary lane (§9), for a new thread selected by the canary hash;
4. the lanes in **effective order**: configured slot order with demoted lanes (§8.5) moved after
   all non-demoted lanes, ties kept in slot order.

### 7.3 Spillover

- While the first lane of the preference list is in state `CLOSED` or `RAMPING` and has no free
  slot, the waiter's acquire is evaluated with `preference = [first lane]` for up to
  `INFERENCE_LADDER_SPILL_WAIT_SECONDS`, measured from the waiter's first poll. After that, the
  full preference list is used.
- A lane in `OPEN` or `HALF_OPEN` (without a free probe slot) is skipped immediately.
- A call that spilled updates the turn lane to the lane that admitted it; the thread's sticky lane
  is then updated on answer completion (§6.1).

---

## 8. Health, breakers and recovery

### 8.1 Health signals

Recorded per lane, per attempt, into 10 s buckets (`…:lane:{lane}:health:{bucket}`):

| Counter / sample | Definition |
|---|---|
| `attempts` | attempts started in the bucket |
| `ok` | attempts that ended with a complete response (usage block received) |
| `fail.{class}` | attempts that ended in a failure of `class` (§8.3) |
| `ttft_ms` | histogram (log buckets: 250 ms × 2^k, k = 0..10) of first-token latency, streamed attempts |
| `decode_tps` | histogram of output tokens ÷ (end − first token), attempts with ≥ 64 output tokens |
| `started_epoch` | the breaker epoch at the time the attempt was admitted |

An outcome is counted toward the breaker only if its `started_epoch` equals the lane's current
`epoch` (§8.2).

### 8.2 Breaker states

| State | Admission fraction | New threads | Probes |
|---|---|---|---|
| `CLOSED` | 1.00 | yes | — |
| `OPEN` | 0 | no | — |
| `HALF_OPEN` | probes only | no | ≤ 3 in flight |
| `RAMPING(s)` | 1.00 for sticky/turn-lane calls; new threads admitted when `hash(thread_id) mod 100 < ramp[s]` | partial | — |

`ramp = [10, 25, 50, 100]`.

Transitions (each transition increments `epoch`):

| From | To | Condition |
|---|---|---|
| `CLOSED` | `OPEN` | in the trailing 60 s: `attempts ≥ 20` and `failures / attempts ≥ 0.30`; **or** `fail.first_token_deadline ≥ 10`; **or** `fail.auth ≥ 1` |
| `OPEN` | `HALF_OPEN` | `now − opened_at ≥ cooldown(trips)` |
| `HALF_OPEN` | `RAMPING(0)` | 3 consecutive probe successes |
| `HALF_OPEN` | `OPEN` | any probe failure; `trips += 1` |
| `RAMPING(s)` | `RAMPING(s+1)` | stage held ≥ 120 s and, over the stage, `attempts ≥ 10` and `failures / attempts < 0.10` and `fail.first_token_deadline = 0` |
| `RAMPING(3)` | `CLOSED` | stage held ≥ 120 s with the same condition |
| `RAMPING(s)` | `OPEN` | in the trailing 60 s: `attempts ≥ 10` and `failures / attempts ≥ 0.30`; `trips += 1` |

`cooldown(trips) = min(30 × 2^(trips − 1), 600)`, where `trips` counts trips in the trailing
3,600 s (`trip_window_start`). Each cooldown is multiplied by a uniform jitter in [0.9, 1.1].

`fail.auth` (HTTP 401/403 from the lane) opens the lane and keeps it `OPEN` until an operator
resets it (`eulen.inference.admission.reset_lane`); the cooldown does not apply.

### 8.3 Failure classes

| Class | Trigger | Counts toward breaker | Same-lane retry (§11) | Lane move (§10) |
|---|---|---|---|---|
| `over_limit_429` | 429 while Eulen's lane leases ≥ `documented_ceiling` − 5% | no | no | yes |
| `busy_429` | any other 429 | yes | yes, after `Retry-After` if ≤ 10 s, else full-jitter backoff | yes |
| `server_5xx` | 500, 502, 503, 504, 529 | yes | yes | yes |
| `connection` | connect error, reset, `RemoteProtocolError` before first token | yes | yes | yes |
| `first_token_deadline` | §10.1 | yes | no | yes |
| `request_timeout` | `INFERENCE_REQUEST_TIMEOUT_SECONDS` elapsed | yes | no | no |
| `stream_deadline` | the rung's `INFERENCE_STREAM_DEADLINE_SECONDS_*` elapsed | yes | no | no |
| `mid_stream` | connection error after first token | yes | no | no (V7) |
| `auth` | 401, 403 | yes (§8.2) | no | yes |
| `rejected` | other 4xx | no | no | no |
| `wire_violation` | missing usage block, missing choices | yes | no | no |
| `paused` | spend fuse / balance (§13.4–13.5) | no | no | yes (lane ineligible) |

### 8.4 Probes

A probe is an ordinary call admitted on a `HALF_OPEN` lane. Probe calls are drawn only from
non-streamed internal purposes (`router`, `memory_lifecycle`, `title`); a streamed or
student-effort call is never admitted as a probe. A probe's outcome is recorded with
`probe = true`.

### 8.5 Error-budget demotion

Per lane SLO: attempt success ratio ≥ 0.99 over 30 days, measured on attempts whose class counts
toward the breaker.

| Burn alert | Windows | Burn-rate threshold | Effect |
|---|---|---|---|
| fast | 1 h and 5 min | 14.4 | lane demoted for 24 h |
| slow | 6 h and 30 min | 6.0 | lane demoted for 24 h |

Demotion moves the lane after every non-demoted lane in the effective order (§7.2) and removes it
as a canary target. It does not change its breaker state or pool capacity. A demotion expires
after 24 h; it is renewed if the triggering condition still holds at expiry.

---

## 9. Canary traffic

- Applies to new threads only (no sticky lane, no turn lane).
- Selection: `h = sha256(thread_id) mod 100`. With `canary = INFERENCE_LADDER_CANARY_PERCENT`,
  slot 2 is the canary lane if `h < canary["2"]`; slot 3 if `canary["2"] ≤ h < canary["2"] +
  canary["3"]`.
- A canary lane must be eligible, `CLOSED`, and not demoted; otherwise the thread takes the
  effective order.
- The canary lane becomes the thread's sticky lane like any other lane.
- Canary attempts are recorded with `canary = true`.

---

## 10. Attempt execution

### 10.1 First-token deadline

For a streamed attempt, the **first token** is the first chunk for which
`adapter.is_first_token` is true: a non-empty `reasoning_content` or `content` delta. SSE
comments, empty lines and role-only deltas are not first tokens.

```
first_token_deadline(prompt_tokens) =
    max(30, 3 × (1.155 + 0.0000425 × prompt_tokens))       # seconds
```

Prompt tokens are the assembler's estimate (`eulen.inference.tokens.count_messages`). When the
deadline elapses before the first token, the attempt is cancelled (connection closed), classified
`first_token_deadline`, its leases released, and the call proceeds per §10.3.

### 10.2 Non-streamed calls

On lanes with `queues_silently = True`, `complete` and `parse` are executed as streamed requests
with `stream_options.include_usage = true`, the first-token deadline applied, and the deltas
assembled into a `Completion` before being returned. On other lanes they are non-streamed and
bounded by `INFERENCE_REQUEST_TIMEOUT_SECONDS`.

### 10.3 Lane move

A call moves to another lane when its attempt fails with a class whose "Lane move" is yes
(§8.3), subject to:

- the call has not moved before (L2);
- no token of the call has been released to the student's event stream (V7). For a grounded
  turn, whose deltas are held until verification (§10.12), the answer call may move before
  release; the failed attempt's billed tokens are recorded as `AbsorbedCause.LANE_MOVE` and the
  move is permitted only while `MeteredTurn._may_absorb` allows it;
- the retry budget grants a token (§11);
- another lane is eligible.

The moved call re-enters acquire with `exclude = [failed lane]`, keeps its waiter's virtual
deadline (no loss of queue position), and does not emit a second `queued`.

### 10.4 Same-lane retry

At most one same-lane retry per call, for classes marked yes in §8.3, with delay
`min(Retry-After, 10)` if present, otherwise `uniform(0, min(4, 0.5 × 2^attempt))`. The
retry re-acquires a lease on the same lane. A same-lane retry consumes a retry-budget token.

### 10.5 Attempt limit

A call makes at most 3 attempts: the first, one same-lane retry, one lane move. SDK-level retries
are disabled on every lane (`max_retries = 0`); all retries are owned by the ladder.

---

## 11. Retry budget

A Redis token bucket, `…:retry_budget`, shared by every process:

- capacity: `INFERENCE_LADDER_RETRY_BUDGET_BURST` (20) tokens;
- refill: `INFERENCE_LADDER_RETRY_BUDGET_RATIO` (0.10) tokens per first attempt admitted, across
  all lanes;
- each same-lane retry and each lane move takes one token;
- with no token available, the call fails per V4 with its original failure class.

ARQ's `retrying` wrapper does not re-run a turn that has reached a terminal generation state; a
re-run of `run_turn` after a worker crash re-acquires admission as a new call.

---

## 12. Data policy

### 12.1 Jurisdictions

| Lane | Jurisdiction | Basis |
|---|---|---|
| deepseek | `CN` | DeepSeek privacy policy: personal data collected, processed and stored in the People's Republic of China |
| deepinfra | `US` | DeepInfra serving infrastructure |
| openrouter | `UNSPECIFIED` | OpenRouter routes to upstream providers in several jurisdictions; constrained by `data_collection: "deny"` (§4.4) |

### 12.2 Policy resolution

A request's data policy is the most restrictive of:

1. the platform policy `INFERENCE_ALLOWED_JURISDICTIONS` (default `["CN","US","UNSPECIFIED"]`);
2. the institution's `allowed_inference_jurisdictions` (new column on `institutions`, nullable;
   null means no restriction) for students whose subscription is an institutional seat;
3. the thread's study group's institution policy for shared threads (§16.5).

A lane is eligible only if its jurisdiction is in the resolved set (L5). The resolved set is
recorded on each attempt as `data_policy` (§13.1).

---

## 13. Billing attribution

### 13.1 Attempt record

Every attempt — successful, failed, cancelled, probe or canary — is recorded as one
`ModelCall`/`ledger_lines` row. New and changed fields:

| Field | Value |
|---|---|
| `provider` | the lane's `provider` (replaces `settings.inference_provider` in `credits.py`, `holds.py`, `readiness.py`) |
| `lane` | lane name |
| `upstream_provider` | OpenRouter's serving upstream; null on lanes 1–2 |
| `model_served` | response `model` (unchanged) |
| `effort_served` | §4.1 |
| `attempt` | 1, 2 or 3 within the call |
| `attempt_outcome` | `ok` or the failure class (§8.3) |
| `probe`, `canary` | booleans |
| `data_policy` | resolved jurisdictions |
| `real_cost_usd` | priced by `(provider, model_served, service_tier)` at `occurred_at`; for lane 3, the response's `usage.cost` when present |

An attempt with no usage block (refused, deadline, connection failure before generation) is
recorded with zero tokens and zero cost.

### 13.2 Price catalog

`eulen/accounts/pricing/catalog.toml` holds one entry per `(provider, model, service_tier)` for
every configured lane. DeepSeek entries carry the peak schedule (§3.3) and are priced at the
rate in force at `occurred_at`. The OpenRouter entry carries the lane-3 `max_price` ceilings
(§4.4) and the credit-purchase fee as a multiplier on `real_cost_usd`.

### 13.3 Holds

A call's hold bound (`request_bound`) is the maximum over its eligible lanes of
`call_bound_usd(lane price, estimated input, max_output_tokens(lane))`, with DeepSeek priced at
its peak rate and OpenRouter at its `max_price` ceiling plus fee. Settlement charges the student
the cost of the attempt that produced the call's result; failed attempts follow §18.9 (platform
or absorbed cost, never the student).

### 13.4 Spend fuses

`spend_ceilings_usd` has one entry per lane provider: `deepseek`, `deepinfra`, `openrouter`.
A tripped fuse makes its lane ineligible (§7.1) until the UTC day turns; calls spill to the next
eligible lane.

### 13.5 OpenRouter balance

Every 60 s, the scheduled worker reads `GET https://openrouter.ai/api/v1/key` with the lane-3
credential and stores `limit_remaining` in Redis. Lane 3 is ineligible while `limit_remaining`
is below the cost of 1,000 calls at the lane-3 hold bound for wire effort `high`.

---

## 14. Observability

### 14.1 Structured log events

| Event | Fields |
|---|---|
| `inference.attempt` | `lane`, `provider`, `upstream_provider`, `purpose`, `effort_served`, `attempt`, `outcome`, `ttft_ms`, `duration_ms`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `probe`, `canary`, `moved_from` |
| `inference.lane_state` | `lane`, `from`, `to`, `epoch`, `trips`, `reason` (the triggering counters) |
| `inference.lane_demoted` | `lane`, `alert` (`fast`/`slow`), `burn_rate`, `until` |
| `inference.lane_moved` | `call_id`, `from`, `to`, `class` |
| `inference.retry_budget_exhausted` | `class`, `lane` |
| `inference.no_eligible_lane` | `purpose`, `data_policy`, `reasons` per lane |
| `inference.openrouter_balance` | `limit_remaining` |

### 14.2 Metrics (§25.3, 10 s resolution)

Per lane: `pool_in_flight`, `pool_capacity_effective`, `state`, `attempts`, `ok`,
`fail.{class}`, `ttft_ms` p50/p95/p99, `decode_tps` p50, `cached_input_share`, `cost_usd`,
`spill_in`, `spill_out`, `moves_in`, `moves_out`, `sticky_hit_ratio`.
Global: `waiting`, `global_in_flight`, `retry_budget_tokens`, `calls_failed_no_lane`.

### 14.3 Alerts

| Alert | Condition |
|---|---|
| Lane open | any lane `OPEN` for > 120 s |
| Ladder exhausted | all eligible lanes `OPEN` or full for > 60 s with `waiting > 0` |
| Lane demoted | `inference.lane_demoted` |
| First-token degradation | lane `ttft_ms` p95 > 0.5 × first-token deadline for 10 min |
| Retry budget exhausted | `inference.retry_budget_exhausted` > 0 in 5 min |
| Over-limit 429 | any `over_limit_429` |
| Credential failure | any `auth` |
| OpenRouter balance low | lane 3 ineligible by §13.5 |
| Spend fuse | existing 50% / 80% / 100% alerts, per lane provider |

---

## 15. Failure semantics

| Situation | Behaviour |
|---|---|
| Lane 1 healthy, slots free | New threads (non-canary) and sticky threads on lane 1 are admitted on lane 1. |
| Lane 1 full | Sticky/turn-lane calls wait up to 2 s, then spill to lane 2, then lane 3. New threads take the first lane with a free slot. |
| Lane 1 silently queueing | First-token deadlines fire; each call moves once to lane 2/3; ≥ 10 deadlines in 60 s open lane 1; new threads stop being assigned to it. |
| Lane 1 outage | Failures open lane 1 within one 60 s window; in-flight calls move once (pre-first-token) or fail per V4 (mid-stream); traffic flows to lanes 2–3 up to their capacity; the remainder queues (V1). |
| Lanes 1 and 2 down | Lane 3 serves up to 80 in flight; the rest queues; calls whose data policy excludes `UNSPECIFIED` queue until lane 1 or 2 recovers. |
| All lanes down | All lanes `OPEN`; calls queue (V1); probes run on each lane's cooldown; "Ladder exhausted" alert fires. A call with no eligible lane fails per V4. |
| Lane 2 at `documented_ceiling` | `over_limit_429` is not counted toward the breaker; the call moves; the over-limit alert fires. |
| Busy 429s under the limit | Same-lane retry within budget; sustained ≥ 30% opens the lane. |
| Mid-stream disconnect after release | Turn fails with `provider_unavailable`; reservation released; no move (V7). |
| Recovery of lane 1 | `OPEN` → `HALF_OPEN` → 3 probe successes → `RAMPING` 10/25/50/100% of new threads, 120 s per stage; threads that moved stay on their lane until sticky idle expiry. |
| Spend fuse tripped on a lane | Lane ineligible until UTC midnight; calls spill. |
| OpenRouter balance low | Lane 3 ineligible; lanes 1–2 unaffected. |
| Credential revoked | `auth` opens the lane until operator reset; calls spill. |
| Redis unavailable | Admission cannot run; calls fail per V4 (`ProviderError`); existing §5 Redis-outage behaviour applies. |
| Retry budget exhausted | Failed attempts end their calls per V4 without retry or move. |

---

## 16. Defaults summary

| Parameter | Value |
|---|---|
| Lane order | deepseek (1), deepinfra (2), openrouter (3) |
| Pool capacity | 600 / 180 / 80 |
| Global capacity | 300 |
| Lease TTL | the attempt's stream deadline + 30 s (930 s at the old universal 900 s; 3,230 s at `_max`) |
| Breaker trip | ≥ 20 attempts and ≥ 30% failures in 60 s; or ≥ 10 first-token deadlines in 60 s; or any `auth` |
| Cooldown | 30 × 2^(trips−1) s, max 600 s, ±10% jitter |
| Half-open probes | 3 in flight; 3 consecutive successes |
| Ramp | 10 / 25 / 50 / 100% of new threads, ≥ 120 s per stage, < 10% failures |
| First-token deadline | max(30, 3 × (1.155 + 4.25e-5 × prompt tokens)) s |
| Attempts per call | ≤ 3 (1 same-lane retry, 1 lane move) |
| Retry budget | 10% of first attempts, burst 20 |
| Spill wait | 2 s |
| Sticky idle | 1,800 s |
| Canary | slot 2: 3%, slot 3: 2% of new threads |
| SLO | 99% attempt success / 30 days; burn 14.4 (1 h & 5 min), 6.0 (6 h & 30 min); demotion 24 h |
| OpenRouter exclusions | `ignore: ["deepseek","deepinfra"]`, `data_collection: "deny"`, `require_parameters: true`, no fp4/int4 |
