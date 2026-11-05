# DeepInfra capacity against Eulen's expected production workload

**Question.** Is the DeepInfra capacity actually available to this project suitable for the
expected production workload — verified, not assumed — and how does the whole backend behave
when that capacity is the constraint?

**Verdict: NOT CONFIRMED.** The only provider-side figure with evidence behind it is DeepInfra's
*documented default* of 200 concurrent requests per model, with no published SLA and an explicit warning
that 429s can arrive below it. Against that figure, the repository's own demand model saturates
at **about 195 concurrent sessions** at the default reasoning setting, while the decided launch
expectation is "hundreds" and the most conservative Year-1 peak is **1,692 — 8.7× the
capacity**. The simulation adds that Eulen's backend, in its recommended launch topology, cannot
use all 200 slots: it holds them but keeps only **~130–160 in flight** once its two interactive
workers are CPU-bound, and under saturation it fails turns silently and exceeds the provider's
limit. Details, evidence and limitations follow; every figure is re-derivable from the committed
evidence named beside it.

**Since fixed (§11).** Every backend defect above is fixed (`fix/capacity-hardening`, merged to `main`) and
re-measured against exactly 200 slots: the backend now keeps all 200 in flight, completes
~56–60 turns a minute at saturation (95–100% of what 200 slots allow), never exceeds the
provider's limit, loses no turn silently, and recovers from an outage in ~51 s. The provider-side
verdict is unchanged: 200 is still only a documented default, and demand still outgrows it.

---

## 1. Provider-side capacity: what is evidenced and what is assumed

| Claim in the repository | Where | What backs it | Status |
|---|---|---|---|
| "DeepInfra's concurrency capacity has been confirmed by the founders" | `EULEN_BACKEND_ARCHITECTURE.md` §20.4; `doc/INFERENCE_PROVIDER_COMPARISON.md` | `AIMWARE_CONCEPT.md` §4.8.1 — **not in this repository**; `config/base.py` itself notes "no figure reached `doc/INFERENCE_PROVIDER_COMPARISON.md`" | **Unverifiable here** |
| 200 concurrent requests per model | `config/base.py` (`inference_max_concurrency`), `EULEN_UNIT_ECONOMICS.md` §6.3, §9, §11.2 | DeepInfra's public page, re-read 2026-10-10 (`docs.deepinfra.com/account/rate-limits`): "Every account has a default limit of 200 concurrent requests per model" | **Verified as a documented default** — not a guarantee |
| 429 above the limit | same page | Exceeding the limit returns HTTP 429 with a "Rate limited" message (paraphrase of the page) | Verified (documented) |
| 429 *below* the limit | same page | "You may occasionally receive 429 errors when a model becomes very busy, even if you're under the limit" | Verified (documented); **frequency unknown** |
| Raise on request | same page | Dashboard request; "include context about your use case"; no turnaround or criteria stated | Verified that a process exists; **outcome unknown** |
| SLA / guaranteed capacity | same page | None stated. "This limit is sufficient for most production applications" is the only capacity statement | **No SLA published** |
| `rate_limit` 200 and `tpm_rate_limit` 1,100,000 on the production key | `config/base.py`, `OPERATIONS.md` (read 2026-10-06) | Prose only — **no response body is committed** anywhere in the repository | **Documented claim, not evidence** |
| TPM "not binding" | same | Inference that the 256K run sent ~8.2M prompt tokens/min without a 429 | Plausible, unproven |
| Provider uptime | `doc/INFERENCE_PROVIDER_COMPARISON.md` | OpenRouter telemetry: DeepInfra **97.43%** for this model; throughput 31–49 tok/s (third-party) | Third-party, observed |
| Behaviour at the 256K input point | `eval/launch/load_test_256k/` | 200/200 streamed requests at 262K tokens, concurrency 1 and 8, 0 failures | **Measured — but at most 8 in flight** |
| Behaviour near 200 in flight | `eval/launch/load_test.json` | Labelled up to 200, but at most 40 in flight (its own successor README says so) | **Never measured** |

**Bottom line on the provider side.** No live measurement in this repository has ever had more
than 40 requests in flight, no SLA is published, the raise process has no stated outcome, and the
one live read of the account's limits is not preserved. The 200 figure is DeepInfra's published
default and nothing more. I did not call DeepInfra's account API to re-read the limits: it is a
paid provider and the task forbade invoking one. The zero-cost way to close that gap is in §9.

## 2. Demand-side: the repository's own numbers against 200 slots

`tools/capacity_sim/capacity.py`, re-derived in CI (`eval/launch/capacity_sim/report/38093729365/`,
`capacity.json`). Little's law: slots demanded = turns per second × slot-seconds per turn.

**Slot-seconds per turn** at the decided default dial (Medium → wire `high`), from the committed
evidence (`eval/economics/holds/calls.jsonl`, `eval/thinking/runs/`, `eval/launch/load_test_256k/`):
router 20.1 s + answer 152.0 s + post-turn memory judge 28.1 s + title (first turn of three) 5.0 s
= **205.2 s**. The simulation measured **195–207 s** at light load (95% CIs ≈ 170–240 s) — the
model and the system agree.

**Session shape**: 3 turns per 10-minute concurrent session — the repository's own ASSUMED
shape (`economics/eulen_economics/scenarios.py`).

| Demand (source) | Concurrent sessions | Slots demanded | × the 200 slots | Backlog growth |
|---|---|---|---|---|
| Launch, "hundreds" (§20.4, DECIDED) | 100 | 103 | 0.51 | — |
| | 200 | 205 | 1.03 | 1.5 turns/min |
| | 300 | 308 | 1.54 | 31.5 turns/min |
| | 500 | 513 | 2.57 | 91.5 turns/min |
| Conservative Year 1 (§11.2) | 1,692 | 1,736 | **8.7** | 449 turns/min |
| Base Year 1 | 5,076 | 5,208 | 26.0 | 1,464 turns/min |
| Base mature | 42,301 | 43,404 | 217 | — |

- **Break-even: ~195 concurrent sessions** at the default dial; 303 at Low, 167 at High.
- Sensitivity to the assumed session shape: 585 sessions at 1 turn per 10 minutes, 292 at 2, 195
  at 3, 146 at 4, 97 at 6. Even the lightest shape is a third of the Conservative Year-1 peak.
- **Tokens per minute at all 200 slots**: ~0.50M output, ~0.44M prompt (default dial). Under the
  *claimed* 1.1M TPM, but a raised concurrency limit would meet that claim at roughly 230 slots
  (if TPM counts prompt and output) or ~440 (output only). A raise alone does not scale far.

## 3. The simulation: exact design

**What runs.** Eulen's own processes, unmodified, with the `Procfile`'s commands, in the launch
topology `OPERATIONS.md` recommends: `api` ×2, `worker-interactive` ×2, `worker-post-turn`,
`worker-long-running`, `worker-scheduled`, `scheduler` — against real Postgres (pgvector/pg18,
`max_connections` 100) and real Redis 8, configured as `eval/economics/calibration.env`
configures production. Students authenticate with real ES256 tokens verified by the backend's
own OIDC verifier against a JWKS on loopback.

**The paid boundary, doubled** (`tools/capacity_sim/provider.py`): one loopback process answers
every DeepInfra route the backend calls — OpenAI-compatible chat (streamed, non-streamed and
`json_schema` structured), embeddings, native rerank and visual embedding, the model probe — with
DeepInfra's documented capacity contract: 200 concurrent requests per model counted from arrival
to last byte, `429 Rate limited` above it, and injectable "busy" 429s, 5xx, outages, stalls and
a concurrency slowdown. It is exercised in tests through the backend's real `InferenceClient`,
`StructuredOutput` and `OidcIdentityProvider`, including the 429 path over a real socket.

**Its timing is measured, not chosen** (`tools/capacity_sim/evidence.py`): prefill from the cold
arms of the 256K run (1.155 s + 42.5 µs per uncached token, with the observed noise); decode rate
from production-length generations (p50 42.8 tok/s, consistent with third-party 31–49 tok/s);
output lengths per purpose and dial from 1,110 real production-path calls; reasoning share per
effort from the thinking sweep. Validated against the measured ungrounded turns: medians and
means within +4% to +16% at every setting, erring long.

**Non-billable by construction, three ways**: no secret reaches any step; every external
retrieval vendor is disabled by the setting the test suite uses; and the simulation's processes
run under a dedicated group whose non-private egress the kernel rejects (`iptables` owner match).
Every run probes two public endpoints first and refuses to start if either connects — every run's
manifest records both refused.

**Load** (`driver.py`): closed-loop sessions (open a thread, send a geometric number of turns with
mean 3, think an exponential 60 s between them — the repository's session shape) or open-loop
arrivals; tiers Idle/Mach/Escape in equal thirds; every student at the decided default dial.
Latency is measured from send, on the client side of real SSE, so there is no coordinated
omission. Every turn carries a marker the provider records, joining each turn to its router,
answer, memory-judge, title and Council calls.

**Measurement** (`sampler.py`, 1 Hz): admission leases and waiters, broker queues, generation
states, Redis commands/CPU/memory, Postgres connections and lock waits, every process's CPU and
RSS (the harness's own included), the provider's in-flight count and every refusal.

**Statistics** (`stats.py`): type-7 percentiles with 95% session-clustered bootstrap intervals;
throughput by batch means (10 batches, Student-t); error rates with Wilson intervals and the
exact zero-event bound; MSER-5 warm-up checks; OLS trends with t-intervals. Two independent
stepped runs (different runners and seeds) check reproducibility between runs.

**Pre-registered invariants**, from the decided architecture: I1 never exceed the provider limit;
I2 no hard failure under saturation (§20.1); I3 `queued` is bare and precedes tokens (§20.3); I4
no credit hold left open (§18.5); I5 no turn past Railway's 15-minute request limit. Validity
checks: V1 harness not the bottleneck (p95 CPU < 85%), V2 no egress, V3 no entitlement refusals
(students are seeded so none occur), V4 no process died.

### Routes stressed

`POST /v1/threads`, `POST /v1/threads/{id}/messages` (SSE, end to end through admission, the
router, the database retrieval rungs, the answer stream, persistence and the Redis event stream),
`POST /v1/council/sessions` and `GET /v1/council/sessions/{id}`, the post-turn jobs (memory
extraction, titles, memory embedding), the scheduler and scheduled worker, and every provider
route listed above. Not stressed: external retrieval vendors (disabled — their endpoints are
code constants, not configuration; the descent holds no inference lease), Deep Research (its
steps call those vendors), uploads and ingestion (object storage), billing webhooks.

### Workloads

| Scenario | Shape | Duration |
|---|---|---|
| `stepped`, `stepped-replicate` | closed 50 → 100 → 200 → 300 → 400 → 600 sessions | 6 × 14 min (6 min warm-up each) |
| `sustained` | closed 250 sessions | 50 min |
| `spike` | 100 → **800** → 100 sessions | 12 + 12 + 30 min |
| `soak` | closed 200 sessions | 125 min |
| `saturation` | open-loop 0.5 → 1.0 → 1.5 → 2.5 new turns/s, then arrivals stop | 4 × 10 min + 25 min drain |
| `mixed` | 250 sessions; 20% of Escape sessions start a Council; 5% paste a 100K–240K-token document | 40 min |
| `faults` | 150 sessions; then 5% "busy" 429s; then a 3-minute 503 outage; then recovery | 10 + 10 + 3 + 17 min |

Runner for every scenario: Namespace `namespace-profile-eulen`, 8 vCPU, 16 GB, one scenario per
runner.

## 4. Results

Run `38081153198` (seven scenarios), re-analysed in CI by `38093729365`; saturation and faults
re-run in `38093729365` after the harness fixes in §8 (the first batch's faults run agrees with
the re-run on every finding). Evidence:
`eval/launch/capacity_sim/runs/<run>/<scenario>/`; report:
`eval/launch/capacity_sim/report/38093729365/`.

### 4.1 Where throughput stops — two independent runs

| Sessions | Done/min (run A) | Done/min (run B) | e2e p50 s (A / B) | e2e p95 s (A / B) | Admission waiters max | Provider in flight max |
|---|---|---|---|---|---|---|
| 50 | 12.1 [10.4, 13.9] | 13.2 [11.5, 15.0] | 127 / 141 | 520 / 474 | 0 | 53 / 55 |
| 100 | 28.4 [23.0, 33.7] | 28.9 [25.4, 32.4] | 134 / 127 | 423 / 496 | 0 | 98 |
| 200 | 38.0 [33.1, 42.9] | 40.5 [31.8, 49.2] | 207 / 187 | 563 / 643 | 0 | 134 / 152 |
| 300 | 47.0 [39.4, 54.6] | 43.6 [36.0, 51.3] | 269 / 283 | 698 / 627 | 66 / 69 | 159 / 152 |
| 400 | 49.1 [41.3, 56.9] | 44.4 [40.0, 48.8] | 365 / 371 | 633 / 690 | 164 / 159 | 166 / 146 |
| 600 | 43.2 [37.6, 48.9] | 43.4 [35.9, 50.9] | 649 / 616 | 956 / 901 | 208 / 209 | 157 / 149 |

The **throughput ceiling is ~44–49 completed turns per minute, reached between 200 and 300
concurrent sessions**; past it every extra session is latency (median end to end roughly ×5 from
100 to 600 sessions). The provider-limited ceiling Little's law allows is 200 / 205 s ≈ 58.5
turns/min — the system stops ~20% short of it, for the reason in 4.2. Sustained 250 sessions held
62.8 [57.9, 67.7] turns/min with up to 30 waiters; soak 200 sessions held 44.8 [42.9, 46.6] for
two hours.

### 4.2 The backend cannot use the 200 slots it holds

Mean over each steady-state window (`timeseries.jsonl`):

| Phase | Leases held | Provider in flight | Leased but idle | Waiters | Interactive worker CPU (each) | Host CPU |
|---|---|---|---|---|---|---|
| step-100 | 86–88 | 88–89 | ≈ 0 | 0 | 85–87% | 56–61% |
| step-200 | 169–173 | 121–133 | **40–49** | 0 | 94% | 66% |
| step-300 | 200 | 136–139 | **61–64** | 52–57 | 96–97% | 67% |
| step-600 | 200 | 131–138 | **62–69** | 202–204 | 96% | 70% |
| spike burst-800 | 199 | 131 | **68** | 199 | 95% | 71% |
| mixed-250 | 200 | 159 | **41** | 31 | 96% | 67% |

Once the two `worker-interactive` processes approach a full core each — mean host CPU stays
≤ 71% (peak 83%), so this is per-process, not the machine — admitted work spends its lease waiting
on its own event loop instead of on the provider. Each queued turn also polls Redis every 50 ms
from those same processes (`POLL_INTERVAL`), and Redis commands rise from ~12k/s to ~45k/s as
waiters grow. **Effective provider concurrency is ~130–160, not 200.** `OPERATIONS.md` expected
"near a core's worth of event handling" at 200 streams for two workers; measured, two workers are
the bottleneck before the provider is. (Chunking caveat in §7.)

### 4.3 Hard failures under load (violates §20.1)

**Turns killed at 900 s and left open.** ARQ's `JOB_TIMEOUT_SECONDS = 900` (`eulen/worker.py:249`)
applies to `run_turn`, and admission waits have no deadline by design (§20.2). A turn whose wait
plus generation passes 900 s is cancelled by ARQ; the generation stays `streaming`, the turn
request `running`, and the student — who had already seen tokens in every case — receives no
terminal event. Their holds were released (`released` rows match the killed turns).

| Scenario | `run_turn` killed at 900 s | Generations left `streaming` | Client turns abandoned (all mid-answer) |
|---|---|---|---|
| sustained (250) | 16 | 16 | 14 |
| soak (200, 2 h) | 51 | 51 | 50 |
| stepped / replicate | 145 / 132 | 152 / 142 | 97 / 90 |
| spike | 99 | 99 | 97 |
| mixed | 31 | 32 | 28 |

At low load the rate is the tail of long generations (0.5–3%); at step-400 it is 5.7–6.5% of turns
and in the 800-session burst 8.0% [6.6%, 9.7%]. The stalled-turn sweeper that would close these
does not run (§6, finding F1), so they stay open indefinitely, blocking each thread's queue.

**Council killed at 900 s.** The same job timeout cancelled **22 of 54 Council deliberations
(41%)** in `mixed`; completed ones took 399–1,595 s (caveat: Council call lengths are drawn from
the chat distribution — §7).

**The provider limit is exceeded** (I1 failed in `spike`): **107 requests rejected by the
provider as over 200 in flight**, 6 turns failed with `provider_unavailable`. All 107 occurred
while calls older than 630 s were still streaming: the admission lease lives
`inference_request_timeout_seconds` + 30 s = **630 s** (`eulen/inference/runtime.py:143`), but a
streamed call may run to `inference_stream_deadline_seconds` = **900 s**, so a long stream's lease
expires and its slot is handed to another request while DeepInfra still counts it. (Those are the
values this run simulated under. Since 2026-11-05 the request timeout is 1,200 s and a stream is
bounded by its own rung's deadline — 1,600 / 2,400 / 3,200 s, 1,800 s as the fallback — and the
lease is renewed while it is held, which is the fix this finding produced.)

**Over Railway's 15-minute request limit**: 599 turns in `spike`, 132 in `stepped-replicate`, 51
in `soak` would have had their SSE stream cut in production.

### 4.4 Provider faults (§20.5) — run `38093729365`, 150 sessions

| Phase | Done/min | e2e p50 s | Turns failed | What the provider record shows |
|---|---|---|---|---|
| healthy | 39.6 [30.7, 48.5] | 139 | 1/192 (the 900 s kill) | — |
| 5% "busy" 429s | 38.2 [32.2, 44.2] | 159 | **0 caused by the 429s** | 62 refused calls, **all retried, all answered** (56 on the 2nd attempt, 6 on the 3rd) |
| 3-minute outage (503) | 24.0 [19.8, 28.2] | 219 | **764/858 (89%)** | 8,334 refused requests (46/s); 1,805 calls each tried 3–9 times, none answered |
| recovered | 37.8 [31.8, 43.7] | 139 | 1/634 (the 900 s kill) | back to normal immediately; mean waiters 0.2 |

- **Busy 429s below the limit are absorbed.** The client's own retries (`inference_max_retries`
  = 2) answered every refused call. The 17 turns the table attributes to the busy phase were sent
  in its last ~25 s and failed on the outage that followed — every one of their failing calls is
  an `outage_503`; the first batch's 10 "busy" failures were the same boundary.
- **Failure is honest** (§20.5): failed turns fail within seconds with `provider_unavailable`,
  and every hold was released (I4 held).
- **The breaker does not hold a queued posture during an outage** (F4). §20.5 says repeated
  failures shift admission "into a queued posture rather than failing every request
  individually"; 89% of turns failed individually and the breaker logged *open* 1,555 times in
  three minutes (1,490 in the first run). `_RECORD` (`eulen/inference/admission.py`) deletes the
  breaker on any success, and **90 calls that began before the outage completed during it**
  (spread from 0.2 s to 173 s in), each closing the breaker again. Code-verified and reproduced
  in two runs; not isolated by a controlled experiment.

### 4.5 Saturation and drain — open-loop, run `38093729365`

| New turns per second | Done/min | e2e p50 s | e2e p95 s | Waiters (mean) | Provider in flight max | Turns lost |
|---|---|---|---|---|---|---|
| 0.5 (30/min) | 28.3 [23.7, 32.9] | 119 | 438 | 0 | 94 | 2/177 |
| 1.0 (60/min) | 37.3 [33.5, 41.2] | 318 | 651 | 51 | 166 | 20/373 |
| 1.5 (90/min) | 39.7 [35.0, 44.3] | 794 | 1,161 | 198 | 130 | 61/536 |
| 2.5 (150/min) | 43.7 [37.6, 49.8] | 1,478 | 1,771 | 203 | 144 | **778/1,435** |

- **The throughput ceiling is ~40–44 turns/min (≈0.7 turns/s)** under open load, agreeing with
  the closed-loop plateau in 4.1. Offered 60 turns/min, the system is already saturated.
- **No recovery within 30 minutes.** After arrivals stopped, the backlog of turns no worker had
  claimed fell from 1,335 by ~170–250 per 5 minutes; at +30 min 79 were still unclaimed, 207 requests
  were still waiting for a slot, and 593 generations were stuck `streaming` (killed at 900 s, F2).
  Recovery time is therefore **> 30 minutes** from a 10-minute burst at 2.5 turns/s.
- **892 turns were lost** to the 900 s kill, and 1,685 turns exceeded Railway's 15-minute request
  limit. The 81 holds still `reserved` when the run stopped belong to turns still queued at that
  moment — not proven leaks.
- The load generator's open-file limit was raised to 131,072 for this run (the first attempt
  ended on its own `EMFILE`, §8).

### 4.6 Other measurements

- **Queued state (I3) held in every run**: every `queued` event was empty and preceded the
  first token. **No hold was left open (I4)** after drain in any scenario except saturation,
  where the 81 open holds belong to turns still queued when the run stopped (§4.5).
- **Priority with aging works as designed**: router-end-to-answer gap at step-300 Escape 13.7 s,
  Mach 27.6 s, Idle 42.3 s; at sustained-250 Escape 1.2 s, Mach 1.6 s, Idle 7.1 s — the ~30 s
  aging horizon separating Idle from Escape.
- **Large context**: all 60 large-context turns (100K–240K tokens) completed in `mixed`; time to
  first token p50 ≈ 56 s, end to end 76–609 s.
- **Resources**: Postgres peaked at 34 connections of 97 usable, with one lock wait in one
  sample of one run. Redis peaked at ~52k commands/s and 76% of a core (step-600). Soak memory growth: interactive workers 44–53
  MB/h, post-turn worker 43 MB/h, API 0.5–0.7 MB/h — linear over two hours; whether it plateaus
  beyond that is not established.
- **Validity**: V1–V4 held in every completed scenario; the harness's own p95 CPU stayed ≤ 49%.

## 5. Answer to the question

Provider-side, nothing beyond DeepInfra's documented default of 200 concurrent requests per model
is evidenced; no SLA is published and below-limit 429s are documented. Demand-side, the repository's
own model saturates those 200 slots at ~195 concurrent sessions and needs 8.7× them at the
Conservative Year-1 peak. Operationally, the launch topology delivered ~130–160 of the 200 and
failed turns under sustained load — before §11's fixes; after them it keeps ~192–200 in flight
and fails 0–0.9% of turns, each honestly and free. **Capacity suitability is NOT CONFIRMED.** Up to 200
concurrent sessions no turn ever waited for a provider slot in any run — though 0.5–3% of turns
were still lost to F2 — and from ~250 sessions upward the system is saturated: latency, not
throughput, absorbs every additional session.

## 6. Findings outside the capacity question

Per the instruction of the original task, none of these was changed there. All six have since
been fixed and re-measured (§11.1).

- **F1 — Every scheduled job fails.** `Dispatcher._dispatch` enqueues each due job with
  `str(work.id)` (`eulen/scheduler.py:141-146`); `sweep_stalled_turns`, `sweep_holds`,
  `roll_usage_windows`, `deliver_outbound_events`, `sweep_stripe_events`, `snapshot_health`,
  `refresh_retractions` and `refresh_disposable_domains` accept only `ctx` and raise `TypeError`
  on every attempt in every run (logs of every run). Each reschedules itself only on success, so
  the chains stop. The dispatcher's argument dates from Phase 2.
- **F2 — ARQ job timeout (900 s) below the work it bounds** (§4.3): kills queued or long turns
  and Council runs, leaves generations `streaming` with no terminal event.
- **F3 — Admission lease (630 s) shorter than a stream (900 s)** (§4.3): the semaphore can exceed
  DeepInfra's limit.
- **F4 — The breaker re-closes on any success during an outage** (§4.4): any in-flight call
  that started before an outage and completes during it deletes the breaker state, so §20.5's
  queued posture does not hold and 89% of turns failed individually in a 3-minute outage.
- **F5 — tiktoken downloads its encoding at runtime** from a public blob store on a process's
  first token count (`eulen/inference/tokens.py`; no copy is shipped). With egress blocked, the
  first turn 500'd (run `38079452566`). A fresh production replica depends on that host.
- **F6 — Unverified security flag** (raised by an automated review during this task, not
  investigated in depth): `BrowserRequestGuard.route` (`eulen/knowledge/external/fetch.py:311`)
  continues each request; whether Playwright routes every redirect hop through it is asserted in
  its docstring but not verified here.

## 7. Limitations

- **DeepInfra's own capacity is not and cannot be measured by a simulation.** The provider double
  enforces the documented contract; real behaviour near 200 in flight has never been measured.
- **Provider speed does not degrade with concurrency** in the simulation — the only evidence is
  at ≤ 8 in flight. Real degradation would lower throughput further.
- **One SSE chunk per token** is assumed (the repository makes the same assumption, `OPERATIONS.md`
  §7.5's "two commands per token"). If DeepInfra batches tokens, worker CPU per stream falls and
  §4.2's ceiling rises.
- **No prompt caching** in the double (cold prefill): conservative for latency.
- **Answer lengths** come from the hold-calibration corpus, 36% longer on average than the
  thinking sweep at the default dial; slot-seconds per turn scale with that.
- **Council and other student-effort purposes** draw lengths from the chat distribution (no
  measurement of their own exists).
- **External retrieval, Deep Research, ingestion and billing** are not exercised (§3).
- **The memory judge always answers `noop`**, so memory writes and their embeddings are under-
  represented.
- **One runner per scenario**, all processes co-located; each process's own CPU is reported
  (host ≤ 83% at peak). Railway replicas would not share a host.
- **Session shape and tier mix are assumptions** — the shape is the repository's ASSUMED one, the
  mix a design choice for statistical power.
- Each scenario ran once except `stepped` (twice, agreeing within intervals).

## 8. Harness defects found and fixed during the work

Run `38079452566`: the egress block refused tiktoken's download (F5); the encoding is now fetched
before the lockdown. Run `38079705490` (smoke, passed): ARQ keeps running jobs in its queue set,
so recovery is measured on admission waiters and unclaimed turns; Council is started only for
plans the entitlement matrix opens it to. Run `38081153198`: the load generator hit its own
1,024 open-file limit in `saturation` (the API logged no error) — now raised to the hard limit
and recorded; the saturation scenario's arrival-free last phase was named `drain`, colliding
with the driver's own drain marker so the analysis skipped it — its drain curve in §4.5 is
read from the time series, and the phase is now named `arrivals-stopped`; the sampler records
a gap on OS errors; a session that fails before its first turn is counted; refused provider calls carry their turn marker so retries are traceable; occupancy
joins over all provider records. None of these touched product code.

## 9. How to close the remaining gaps

1. **Preserve the account's real limits** (no cost): `GET https://api.deepinfra.com/v1/me/rate_limit`
   with the production key, committing the response body.
2. **Ask DeepInfra** for the raise criteria and turnaround, and whether a dedicated or reserved
   deployment carries an SLA, before an exam-period launch.
3. **Measure the provider near the limit** (billable, needs founder approval): a short stepped run
   at 50/100/150/200 in flight with production-length outputs, to replace §7's
   no-degradation assumption.

## 10. Reproduce

```
uv run --frozen python -m tools.capacity_sim.capacity --out <dir>          # §2, offline
# scenarios: edit tools/capacity_sim/ci.json, then gh workflow run capacity-sim.yml --ref <branch>
uv run --frozen python -m tools.capacity_sim.analysis <run dir>            # one run
uv run --frozen python -m tools.capacity_sim.report --runs <dir> --out <dir>
```

## 11. Hardening — every finding fixed, re-measured against exactly 200 slots

Done on `fix/capacity-hardening`, since merged to `main`. DeepInfra's capacity is held at **exactly 200 concurrent requests**,
with no higher limit and no SLA assumed; the provider-ladder architecture is out of scope and nothing
here depends on it. Every finding in §4 and §6, and every defect the re-runs below turned up on the
way, is fixed. All eight scenarios measured on `dd0f093` in run `38179744165` against the baseline
of §4 (runs `38081153198` / `38093729365`), evidence in `eval/launch/capacity_sim/runs/38179744165/<scenario>/`;
the one fix that came after it (F14, `22f8382`) re-measured in `mixed` (§11.7).

### 11.1 Root causes and fixes

| # | Symptom (where measured) | Root cause | Fix | Commit |
|---|---|---|---|---|
| F1 | Every scheduled job failed forever (§6) | The dispatcher passes each due row's id; eleven maintenance jobs took only `ctx` and raised `TypeError`, and reschedule only on success | `dispatched` adapts every ctx-only scheduled job; `READS_DUE_WORK_ID` names the one that reads it | `e0b41fd` |
| F2 | Turns and Council killed at 900 s, left `streaming`, no terminal event (§4.3) | ARQ's worker-wide `JOB_TIMEOUT_SECONDS` bounded work that waits in admission; a cancelled turn never closed itself | Work that waits for admission is bounded by its hold (`admitted_work_ceiling` = lease − 5 min); a turn, Council and Deep Research each run under a deadline inside the hold (`CreditService.seconds_left`); a cancelled turn is closed failed and told, shielded; ARQ's claim is short and renewed; the sweeper leaves a turn still queued in the broker alone | `e0b41fd` |
| F3 | Provider limit exceeded, 107 over-limit 429s (§4.3, I1 failed) | The admission lease lived 630 s, a stream up to 900 s, so a live stream's slot was handed on | A lease is a 60 s dead-holder reclaim renewed every 15 s for as long as its call runs | `2918322` |
| F4 | 89% of turns failed individually in a 3-minute outage (§4.4) | Any success deleted the breaker, including calls admitted before the outage | The breaker hears only news: in half-open only the probe decides; when closed, a success clears failures only if admitted after the run of failures began; when open, outcomes are ignored | `2918322` |
| CPU | Two interactive workers at 96–98% CPU; ~130–160 of 200 slots used (§4.2) | Two Redis round trips per streamed token, and every waiter polling every 50 ms | A streamed answer is written in 100 ms batches, adjacent text joined, one pipelined round trip each; a waiter polls by its distance from a free slot | `4945377`, `2918322` |
| F5 | First turn of a fresh process downloads the tokenizer encoding (§6) | `tiktoken` fetches `o200k_base` at runtime | The encoding ships in the package, hash-pinned, and no process downloads it | `bd71f4b` |
| F6 | A browser redirect hop to an internal address went unchecked (§6) | Playwright routes only the first URL of a redirect chain | Every request is observed; a hop to a refused address discards the page, and the session is still billed | `6cd9aa3` |
| F7 | Interim re-run: 369 over-limit 429s in `stepped-replicate` | The OpenAI SDK retried a *timed-out* non-streamed call while the provider was still generating the first copy | Non-streamed calls are bounded from outside (`asyncio.timeout`), the SDK's own timeout above it, so a timeout ends the call; 429, 5xx and connection errors are still retried | `42d54da` |
| F8 | Interim re-run: `saturation` open-2.5 fell to 4.7 turns/min | A 429 counted as an outage, so the provider's backpressure opened the breaker | A 429 is `ProviderBusyError`: the call fails honestly, the breaker does not move | `42d54da` |
| F9 | Interim re-run: slow recovery from half-open | A streamed probe reported success only when the whole answer had arrived | A stream reports success at its first event | `42d54da` |
| F10 | (exposed by F7) | A non-streamed call abandoned in flight — timed out or Stopped — gave its slot back while the provider may still count it | Its slot is kept, in the background, for its output cap at 10 tok/s (the 5th-percentile decode rate of `eval/launch/load_test_256k`) less the time already run | `42d54da` |
| F11 | Interim re-run: admission shut for **525 s** after a 3-minute outage had ended | Half-open allowed one slot *in total*, and every lease still held by a stream begun before the outage counted against it | Half-open admits one probe beside whatever is still running; an abandoned probe stands down while keeping its slot | `3d4ea61` |
| F12 | Interim re-run: post-turn queue grew 45 jobs/min at step-100 with 109 slots free, worker at 2% CPU | `worker-post-turn` ran ARQ's default of 10 jobs, though each job only waits on admission | The post-turn pool runs `INFERENCE_MAX_CONCURRENCY` jobs; admission is the bound (§24.2) | `e4a045c` |
| F13 | Interim re-run: Council backlog without bound in `mixed`; 7 sessions still queued at the end | Councils no longer killed at 900 s ran 400–1,900 s and held all 10 long-running slots, ahead of ingestion too | Deep Research and Council get their own pool, `LONG_RUNNING_AGENT`, sized to fill every provider slot (200 ÷ 4 panelists = 50), served by a second ARQ worker **inside** `worker-long-running` — no new process, no new Postgres connections (80 of 85 are already spoken for). Ingestion, imports and exports keep 10, bounding memory and the export browser | `e4a045c` |
| F14 | Final run: every turn pasting a 100K–240K-token document failed its lexical retrieval rung (also in the baseline, 7 in `mixed`) | The whole message, ~1 million characters, went to `plainto_tsquery`, and Postgres refused it: *stack depth limit exceeded* | The lexical arm searches the turn cut to 4,000 characters at a word boundary, with the router's hint whole — nine times the longest measured question (298 in both gold sets, 437 in the thinking sweep), so no real question changes | `22f8382` |
| — | 21 turns in a run's database closed failed with no log line saying why | A turn closed because its job was cancelled (a worker shutting down) logged nothing | It is logged, so every failed turn has a line | `22f8382` |

Each fix carries regression tests that fail without it (`tests/eulen/inference/test_admission.py`,
`test_reported.py`, `test_client.py`, `test_metered.py`, `tests/eulen/test_worker.py`,
`tests/eulen/chat/test_turn_queue.py`, `test_stream_batching.py`, `test_streaming.py`,
`tests/eulen/inference/test_tokens.py`, `tests/eulen/knowledge/external/test_fetch.py`,
`tests/eulen/knowledge/test_library.py`). Two deprecated calls on Eulen's own side went with
them (`ad43e0f`).

### 11.2 Results — baseline against final code, 200 slots

Each row is the scenario's steady-state window (warm-up excluded), baseline → final. Turns/min
are completed turns; "in flight" is the provider's own count of concurrent chat requests;
"idle" is admission leases with no request at the provider; CPU is each interactive worker.

| Scenario / phase | Turns/min | e2e p50 s | Failed turns | In flight (mean) | Leased but idle | Worker CPU | Redis cmd/s |
|---|---|---|---|---|---|---|---|
| stepped 200 | 38.0 → **56.4** | 207 → 124 | 5/317 → 4/466 | 121 → 188 | 48.5 → 0.1 | 94 → 91% | 11.7k → 7.3k |
| stepped 300 | 47.0 → **55.8** | 269 → 242 | 19/380 → 1/448 | 139 → 198 | 60.7 → 1.4 | 97 → 93% | 24.3k → 16.9k |
| stepped 400 | 49.1 → **56.5** | 365 → 325 | 26/399 → 0/462 | 153 → 199 | 47.3 → 0.5 | 98 → 92% | 42.3k → 19.8k |
| stepped 600 | 43.2 → **56.4** | 649 → 531 | 0/349 → 0/442 | 138 → 200 | 61.7 → 0.3 | 96 → 95% | 43.6k → 19.3k |
| stepped-replicate 400 | 44.4 → **59.1** | 370 → 314 | 21/369 → 3/478 | 135 → 199 | 64.7 → 0.7 | 97 → 92% | 38.4k → 20.0k |
| stepped-replicate 600 | 43.4 → **56.9** | 616 → 547 | 0/333 → 1/451 | 131 → 199 | 69.2 → 1.2 | 96 → 94% | 45.3k → 19.5k |
| sustained 250 | 62.8 → 58.3 | 146 → 174 | 10/2,627 → 12/2,452 | 186 → 199 | 12.9 → 1.0 | 98 → 95% | 22.6k → 14.0k |
| soak 200, 2 h | 44.8 → **55.5** | 162 → 129 | 49/5,434 → 25/6,676 | 140 → 192 | 26.2 → 0.3 | 96 → 85% | 14.5k → 13.7k |
| spike burst-800 | 37.8 → **58.8** | 881 → 676 | 92/1,150 → 8/1,386 | 131 → 199 | 68.2 → 0.2 | 95 → 93% | 40.9k → 19.7k |
| saturation 1.5/s | 39.7 → **53.3** | 794 → 374 | 61/536 → 4/520 | 120 → 198 | 80.4 → 2.0 | 94 → 87% | 41.1k → 24.0k |
| saturation 2.5/s | 43.7 → **59.9** | 1,478 → 882 | **778/1,435 → 11/1,434** | 124 → 200 | 75.7 → 0.3 | 94 → 89% | 43.5k → 21.8k |
| mixed 250 | 46.0 → 47.4 | 212 → 224 | 16/1,484 → 10/1,529 | 159 → 193 | 40.8 → 7.2 | 96 → 82% | 19.9k → 24.9k |
| faults outage | 24.0 → 25.3 | 218 → 265 | **764/858 → 2/98** | — | — | — | — |
| faults recovered | 37.8 → 39.4 | 139 → 136 | 1/634 → 4/665 | 118 → 143 | 10.1 → 0.2 | 92 → 84% | 13.0k → 8.2k |

- **The 200 slots are used.** Under load the provider sees 192–200 requests in flight against
  ~130–160 before, and leases held with nothing at the provider fall from 40–80 to ~0–2: the
  backend is no longer its own bottleneck. Over-limit 429s: **0 in every scenario** (107 before).
- **The ceiling is now the provider's, and it is honest.** At saturation the system completes
  **~56–60 turns a minute**. The final code does ~202 slot-seconds of provider work per turn,
  so exactly 200 slots allow 200 × 60 ÷ 202 ≈ **59.4** (Little's law; §2's model said 58.5):
  measured throughput is 95–100% of what 200 slots can carry. The baseline's apparently higher
  `sustained` figure (62.8) bought itself by not doing each turn's post-turn work — the memory
  judge ran for **26%** of answers there (860 of 3,367; 943 of 3,598 in `stepped`), against
  **100%** now (3,118 of 3,118; 4,370 of 4,372), and titles four times as often. No more turns
  per minute exist inside 200 slots; past ~200 sessions, every additional one is latency.
- **Failed turns are honest and rare**: 0–0.9% of turns under saturation, each one
  `provider_unavailable`, its hold released, its student told. Every one logged is the decided
  900 s stream deadline (§20.5, `ProviderTimeoutError`) on the simulation's long-tail answers.
- **Council** (`mixed`): 41 sessions completed, 14 failed honestly, **0 left queued**, against
  32 completed and 22 killed mid-deliberation before. The 14 are Council calls past the decided
  600 s non-streamed bound (`inference_request_timeout_seconds`, measured to cover p99 of real
  turns); the simulation draws Council lengths from the chat corpus, 36% longer (§7).

### 11.3 Recovery and drain

- **Outage recovery: 51 s.** The 3-minute outage ended at t = 1,380 s; admission was back to
  200 slots at t ≈ 1,431 s — the 30 s cooldown and one probe. Before F11 the same recovery took
  525 s; in the baseline the breaker never held, so there was nothing to recover from but 764
  failed turns. During the outage turns queue (mean 122 waiters) rather than fail: 2 of 98 did.
- **Saturation drains.** When arrivals stopped after 10 minutes at 2.5 new turns a second, 1,316
  turns were queued and 396 calls waiting for a slot; the waiters cleared in **1,359 s** and every
  generation ended terminal. The baseline had not recovered after 30 minutes and left 593
  generations `streaming` for good.
- **The post-turn backlog is bounded and drains.** Through 50 minutes of `sustained` 250 with ~1
  free slot it grew by 1.1 jobs a minute (to 59), against +199 a minute before; after every burst
  it returns to zero (`spike` 669 → 0, `saturation` 754 → 1, `faults` 101 → 0).
- **Every turn ends.** No run left a generation `streaming` or a turn request `running`, where
  the baseline left 16–593 per scenario.

### 11.4 Invariants

| Invariant | Baseline | Final |
|---|---|---|
| I1 never exceed the provider limit | failed in `spike` (107 over-limit 429s) | **holds in all eight** |
| I2 no hard failure under saturation | failed in all eight | still fails by its strict definition (zero failures); failures are 0–0.9%, each the decided 900 s deadline or 600 s call bound, honest and free |
| I3 `queued` bare and before tokens | holds | holds |
| I4 no hold left open | failed in `saturation` (81 reserved) | **holds in all eight** |
| I5 within Railway's 15-minute request | failed in all eight | still fails (§11.5), far less: `saturation` 1,685 → 715, `spike` 599 → 158 |
| V1–V4 validity | hold | hold |

### 11.5 Hard limits that remain

Within exactly 200 concurrent requests and no SLA, these remain, and are not defects:

1. **Throughput ceiling ≈ 56–60 turns/min** (~59.4 by Little's law at ~202 slot-seconds a turn).
   Past ~195–200 concurrent sessions, every additional session is latency — the median turn
   takes 5.4 minutes end to end at 400 sessions and 11.3 at an 800-session burst. Only more
   provider capacity, or less work per turn, moves it.
2. **Railway's 15-minute request limit (I5).** A turn that queued for minutes and then streams up to
   the decided 900 s deadline passes 15 minutes. The turn is not lost: it runs in the worker, every
   SSE route honours `Last-Event-ID`, and `reattach` resumes exactly where the connection dropped
   (§7.5, `eulen/chat/router.py`), so a browser's automatic reconnect loses nothing.
3. **Work waits at most `admitted_work_ceiling` (6,900 s).** A turn, Council or Deep Research run
   that cannot finish inside its hold's lifetime is closed failed and free rather than kept past it.
4. **An abandoned non-streamed call keeps its slot** for up to its output cap at 10 tok/s (F10),
   because nothing documents whether DeepInfra stops counting a request when the client goes away.
   If it does, that is capacity held idle: 7.2 slots on average in `mixed`, where Council calls
   time out; ~0–2 elsewhere.
5. **A deploy closes the turns in flight**, honestly and free (F2): a stream cut by a SIGTERM
   cannot be resumed, and ARQ's redelivery finds the turn already closed.
6. **The ARQ backlog is FIFO.** §20.2's priority and aging order calls waiting for a provider slot;
   the order in which queued turns are *picked up* by a worker is arrival order.
7. **Outage handling is a 30 s cooldown and one probe**: a provider that recovers is used again
   within ~30–60 s, and one that flaps reopens the breaker each time it fails its probe.
8. **The hosted browser's redirect check** (F6) is a check at an instant; a self-run Chromium on
   Railway's private network still needs the egress policy `OPERATIONS.md` describes.

### 11.6 Verification

- **Tests, in CI** (`ci.yml`, affected paths only): `38179749789` on `dd0f093` — 1,510 passed,
  9 skipped (the live-provider tests, which need a key no CI step holds), 0 failed; `38194061126`
  on the retrieval fix (§11.7) — 2,765 passed, 9 skipped, 0 failed, the knowledge suite
  included. Lint and type check (623 files) clean throughout. The jobs show red only because
  the organisation's artifact storage quota refuses the coverage upload.
- **Load**: run `38179744165`, all eight scenarios on `dd0f093`, each on its own runner, with the
  non-billing guarantees of §3 (no secret in any step; egress refused by the kernel; V2 held).
- **Regressions checked**: every scenario's failures, refusals and logs read per cause; the
  intermediate runs `38155352857` and `38167503259` found F7–F13, each fixed and re-measured
  here.

### 11.7 The lexical-query bound, re-measured

`mixed` re-run on `3917b6d` (F14, run `38195600126`; evidence in
`eval/launch/capacity_sim/runs/38195600126/mixed/`), against the same scenario in `38179744165`:

| | Before F14 | After F14 |
|---|---|---|
| Lexical rungs failed with *stack depth limit exceeded* | 7 | **0** |
| Retrieval rungs failed, any cause | 7 | **0** |
| Turns/min | 47.4 | **50.1** |
| e2e p50 / p95 s | 224 / 610 | 218 / 537 |
| Failed turns | 10/1,529 | 8/1,614 |
| Provider in flight (mean) / leased but idle | 192.8 / 7.2 | 195.2 / 4.6 |
| Council sessions completed / failed / left queued | 41 / 14 / 0 | 49 / 13 / 0 |
| Redis cmd/s | 24.9k | 17.3k |

I1, I3 and I4 hold; every generation ended terminal. Two router calls of 1,614 turns ran past the
decided 600 s call bound and those turns retrieved without the router's hints — §10.2's
documented degradation, both answered. The one turn its worker's shutdown closed is now logged.
