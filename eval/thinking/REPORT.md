# The production thinking level for `deepseek-ai/DeepSeek-V4-Flash-0731`

> **Economics note, 2026-09-27.** The credit figures in §7 ("absorbed vs the 3.70 charge", the
> weights and `w_aux`) describe the peg-era credit. Since the fixed-dollar credit
> (`EULEN_BACKEND_ARCHITECTURE.md` §18.3, §32.75) every turn is charged its exact catalogued
> cost, so no arm is absorbed; the dollar-per-turn figures are unaffected. The quality findings
> and the decided default effort are unaffected.

**Status: complete.** Every number here is reproducible from the files beside it:
`PREREGISTRATION.md` (written first, amended only in dated sections that say what changed
and why), `corpus.json`, `route_contract.json`, `judge_selection.json`, `runs/*.jsonl`
(every turn, including the failed ones), `judgments/*.jsonl` (every judgment, including the
superseded panel's), `subagent/` (judge C's raw marks), and `statistics-*.json` (every
number in §5 onward).

**The short answer.** `DEFAULT_REASONING_TEMPERATURE` stays `MEDIUM` → wire `high`
(**[DECIDED — founder, 2026-09-20]**). No arm separated on quality; the reliability gate
failed on English by 0.008 so no winner is declared; and the rule's mechanical pick of
`xhigh` did not replicate out of sample. Six production defects were found along the way,
four fixed, two escalated.

---

## 1. What was asked, and what governs the answer

Which single wire `reasoning_effort` Eulen should serve a chat turn at **by default**.

Three constraints bound the answer, and two of them are founder decisions that this
investigation does not get to take:

| Constraint | Where | Consequence |
|---|---|---|
| The served model is fixed | `AIMWARE_CONCEPT.md` §4.2.1 | The model is not a variable. Only `reasoning_effort` is. |
| Eulen never sends `none` | §9.5, `LADDER` — **[DECIDED — founder, 2026-08-25]** | `none` is measured as a reference point and is ineligible for selection. |
| The ladder is a uniform one-step offset | §9.5, §32.34 — **[DECIDED]** | Only `medium`, `high` and `max` are reachable by moving the default dial alone. |

And one more that only surfaced on reading the code: **Idle's reasoning ceiling is
`MEDIUM`** (`eulen/accounts/entitlements.py`). `DEFAULT_REASONING_TEMPERATURE` must be a
position every tier can select — `tests/eulen/inference/test_reasoning.py` asserts it — so
the default may be `LOW` or `MEDIUM`, never `HIGH`. Through `LADDER` that means the
autonomously reachable defaults are exactly two:

- `ReasoningTemperature.LOW` → wire **`medium`**
- `ReasoningTemperature.MEDIUM` → wire **`high`** ← today

Anything else — wire `minimal`, `low`, `xhigh` or `max` as the default — requires the
founder to move `LADDER`, Idle's entitlement ceiling, or both. §7 puts that decision to
them with the measurements attached rather than taking it here (§8.2, §8.8).

## 2. What the route actually accepts and does

Measured against `https://api.deepinfra.com/v1/openai` on 2026-09-19, not assumed.
`eval/thinking/route_contract.json` carries the raw evidence.

**The vocabulary is seven values**, and the route names them in its own rejection:

```
none | minimal | low | medium | high | xhigh | max
```

`off`, `default`, `auto` and the empty string are all rejected with `422` before the
balance check, which is what makes the set checkable independently of funding. §9.3's
original `off | low | high | max` reading was already corrected in the code; this run
confirms the correction and adds `minimal` and `xhigh`, which Eulen does not use.

**`none` genuinely disables thinking**: it returns `reasoning_tokens: 0` and an empty
`reasoning_content`, rather than merely reducing the trace.

**Reasoning tokens are billed at the output rate.** They sit inside `completion_tokens`,
and DeepInfra's own `estimated_cost` reconciles exactly with
`prompt × $0.06/M + completion × $0.18/M`. §18.6's settlement arithmetic was therefore
already correct, and nothing in this work reprices anything.

**The route reports the reasoning breakdown inconsistently — but far less so on real
turns than an isolated probe suggests.** On short synthetic prompts,
`completion_tokens_details` went missing about a third of the time: three SDK-streamed
calls on one identical prompt returned 286, 208 and *absent*, and three raw-SSE calls on
the same prompt returned *absent*, 189 and 225. It is a property of the route rather than
of the client or of streaming.

Over the arm sweep's real production turns the picture is much better, and the fuller
measurement is the one to believe:

| Arm | turns with the breakdown reported |
|---|---|
| `none`, `minimal`, `low`, `medium`, `high` | 100% |
| `max` | 98% |
| `xhigh` | 85% |

So the instrumentation added in §3.3 is usable in practice, not merely present. What has
not changed is the requirement that a reader keep `None` (not reported) apart from `0`
(reported as zero, which is what `reasoning_effort: none` genuinely returns) — the gap is
small, but averaging the two together would still understate every turn the route was
quiet about.

**Seven values, three behaviours.** The most consequential thing this run measured about
the parameter itself needs no judge at all. Paired Wilcoxon on reasoning tokens, the same
task at both arms:

| Comparison | n | mean difference | p |
|---|---|---|---|
| `minimal` − `none` | 70 | **+2,063** | 3.6e-13 |
| `low` − `minimal` | 67 | −118 | 0.19 |
| `medium` − `low` | 67 | +60 | 0.34 |
| **`high` − `medium`** | 62 | **+2,832** | 4.6e-08 |
| `xhigh` − `high` | 55 | +1,171 | 0.019 |
| `max` − `xhigh` | 53 | +235 | 0.86 |

`minimal`, `low` and `medium` are statistically indistinguishable from each other — every
comparison inside that band is null. So the route's seven-value vocabulary collapses to
**`none`, a light band, and a heavy band**, with one decisive step at `medium` → `high`
that roughly doubles reasoning spend.

**This bears directly on §9.5's ladder.** The offset exists, in the architecture's own
words, to keep "four distinct behaviours" and to keep the internal rung "strictly cheaper
than anything a student selects". On this evidence it keeps three: the internal rung
(`low`) and a student's Low (`medium`) are the same behaviour, and only Medium → High
(`high` → `max`) and Low → Medium (`medium` → `high`) cross a real boundary — the latter
being the only large one. The reasoning behind the offset is sound; one of its premises is
not, and §9 says what follows.

**The route discards `reasoning_content` on input.** This is the measurement with the
largest consequence in the whole exercise, and §3 is about what it broke.

| Request | `prompt_tokens` |
|---|---|
| Three messages, no trace | 25 |
| Same three, with 2,801 `tiktoken` tokens of `reasoning_content` on the assistant turn | **25** |
| Same three, same text moved into `content` | 2,826 |

## 3. Defects found, and what was done about each

Six, all in the path this investigation had to read anyway. Four are fixed and verified by
running rather than by reasoning (§8.6, §8.8). Two are open and escalated: §3.5's timeout
is sized in §9 once the level is chosen, and §3.6 is an architectural decision that is not
this investigation's to take.

### 3.1 The context estimator charged the budget for text the model never reads

**What.** `eulen/inference/tokens.py`'s `count_message` counted every string on the wire
message, `reasoning_content` included, with a docstring explaining that a budget ignoring
it "would understate a reasoning-heavy thread by exactly the amount that matters most."
The premise was reasonable and, as §2 shows, false: the route drops the field.

**Why it matters.** §8.1's context budget is one shared total that §8.4's priority order
evicts against. Phantom tokens evict real retrieved passages and real conversation history
to make room for nothing, and `ensure_floor_fits` can refuse a turn that would have fit.
**The error grows with the reasoning dial**, so it was worst exactly where a student had
asked for the most thought — and it silently biased this very experiment against the high
arms until it was fixed.

**Measured, before and after, and honestly.** Before the fix, one turn-3 estimate was
**13,375 tokens against the provider's 3,161 — +323%**. After it, across **all 502 turns**
of the sweep:

| | after the fix |
|---|---|
| median divergence | **−3.1%** |
| mean | −4.8% |
| p10 / p90 | −13.6% / +2.9% |
| inside §8.7's ±10% tolerance | **69% of turns** |
| worst case | −17% / +9% |

So the fix is large and real, and the remaining error is **not zero**. Roughly three turns
in ten still sit outside §8.7's band, and the residual now leans *low* — the estimator
slightly under-counts rather than wildly over-counts.

**The sign is the part worth watching.** `tokens.py`'s own rule is that estimates round up,
because "a budget built on an underestimate overruns the real window, and the failure lands
on the provider as a rejected request after the reservation has already been taken." A
−17% worst case is not dangerous against a 262,144-token budget carrying turns of about
10,000 — but it is the wrong direction, and it is now a measured baseline rather than an
assumption.

What remains is a different and smaller problem from the one fixed here: `tiktoken`'s
`o200k_base` standing in for a tokenizer DeepSeek does not publish, which `tokens.py`
already names as a controlled approximation. §8.7's reconciliation had been logging the
old +323% divergence correctly the whole time; nothing had read it. The figures above are
what it should be read against from now on.

**Fixed** by `tokens.UNCOUNTED_KEYS`, a named list with a measurement behind its one entry.
**The `reasoning_content` round trip itself is untouched** — it is §9.3's rule, it now
provably costs nothing, and a provider that starts reading the field should find Eulen
already sending it. The provider-side fact is pinned by a live test
(`test_the_route_does_not_count_a_reasoning_trace_it_was_sent`) so a change in it is a red
test rather than a silent regression.

### 3.2 Two agent-task shapes crashed at request construction, leaking the reservation

**What.** `eulen/agent/tasks.py` called `effort_for(Purpose.AGENT_TASK, None)` at both the
recurring-monitoring digest and the deadline-prep assembly. `AGENT_TASK` is not in
`UNREASONED_PURPOSES`, so `effort_for` raises `MissingReasoningTemperatureError` — and it
is a `ValueError`, so neither call site's `except InferenceError` caught it.

**Why it matters.** The raise happens while constructing `InferenceRequest`, which is
*after* `credits.reserve` and *before* the `try` that would have settled it. Both task
shapes therefore failed outright and left the reservation held. `TaskKind.RECURRING_MONITORING`
and `TaskKind.DEADLINE_PREP` are both dispatched in `_run` — these are live paths, not dead
code.

**Fixed** with `TASK_TEMPERATURE = ReasoningTemperature.LOW`, following the precedent
`eulen/retention/recap.py` already set for the third call site that shares this purpose: a
scheduled call has no student dial to read, so the rung is fixed and documented. Low
because both shapes are phrasing over material already gathered, and because it is the
cheapest rung a student can select — a task can never cost more per call than the turn
that scheduled it would have.

**Guarded** by a test that reads the repository's own AST rather than the function:
`test_no_reasoned_purpose_is_called_without_a_temperature` walks every `effort_for(...)`
call in `eulen/` and fails on any that passes `None` for a purpose requiring a dial. A unit
test of `effort_for` could not have caught this, because `effort_for` was behaving exactly
as specified. What was wrong was the call.

### 3.3 Nothing recorded what a reasoning setting actually cost

**What.** `generations.reasoning_effort` has recorded what Eulen *asked* for since
migration 0001. `usage_from` read the cached-input detail and dropped
`completion_tokens_details` on the floor, so no column, no event and no query could say
what that request *consumed*.

**Why it matters.** §25.3 watches the cached-versus-uncached ratio for prefix-cache
regressions and had no equivalent handle on the reasoning dial at all. A change in what a
level costs — the provider's, or a future change to `LADDER` — would have been invisible in
production. It is also why this experiment had to measure out of band.

**Fixed** end to end: `Usage.reasoning_tokens` (nullable, because `None` and `0` are
different facts), `TurnRecord.usage_reasoning`, and
`generations.usage_reasoning_tokens` via migration `0014`, expand-only and with no
backfill — rows written before the column existed are genuinely unknown, and writing zeros
into them would manufacture a measurement nobody took.

**It is a breakdown of the output count, never an addition to it.** Nothing about §18.6's
settlement, §25.2's ledger or the Tinybird cost stream changes, and
`tests/eulen/chat/test_reasoning_accounting.py` asserts that directly — if it ever fails,
the same tokens are being billed twice.

### 3.4 One method now decides what effort a turn runs at

**What.** Three call sites computed `effort_for(Purpose.CHAT, dial)` independently: the
`generations` row `prepare` writes, the generation itself, and §10.12's corrective
regeneration. They agreed, but nothing made them agree, and a row recording an effort other
than the one sent is a row that lies about the turn it describes.

**Fixed** by `TurnRunner.effort`, which all three now call. It is also the seam the arm
sweep drives — an arm pins the effort there and every other step of the turn stays the
production one, exactly as `tools/gold_answers.py`'s recorder overrides `ground` and
`assemble`. That is what makes this a measurement of the product rather than of a
benchmark harness.

### 3.5 The 120-second request timeout is sized for a world this model does not live in

**Open at the time of writing; the fix is sized in §9, once the production level is chosen,
because the right value depends on it.**

`inference_request_timeout_seconds` is 120, and its own docstring says why that number is
provisional: *"§33.1 item 3's load test against the real 256K operating point is what
replaces this estimate with a measurement."* This run is that measurement, for the one
dimension the load test did not vary.

A **streamed** turn is not exposed: `httpx`'s read timeout measures the gap between bytes,
and a streaming generation never goes quiet for two minutes. But three paths call
`complete` rather than `stream`, at the **student's own effort**: §10.12's corrective
regeneration, Council's takes and synthesis, and Deep Research's plan and synthesis. For
those, 120 seconds is a ceiling on the whole call.

Measured over the **complete** sweep — 504 turns, 72 per arm, at the balanced 8-concurrent
interleaving:

| Arm | p50 | p90 | p95 | p99 | worst | over 120 s |
|---|---|---|---|---|---|---|
| `none` | 43 s | 76 s | 87 s | 117 s | 183 s | 1% |
| `minimal` | 98 s | 162 s | 178 s | 216 s | 253 s | 33% |
| `low` | 85 s | 178 s | 195 s | 311 s | 422 s | 28% |
| `medium` | 87 s | 133 s | 160 s | 244 s | 275 s | 21% |
| **`high`** ← today's default | 111 s | 271 s | 401 s | 601 s | 657 s | **49%** |
| `xhigh` | 163 s | 410 s | 578 s | 1,088 s | **1,457 s** | **61%** |
| `max` | 139 s | 488 s | 562 s | 830 s | 874 s | 60% |

Two readings of that table. **`none` is the only arm that reliably fits inside the current
timeout** — every other arm exceeds it on a fifth to three-fifths of turns. And the tail is
brutal at the top: `xhigh`'s worst turn took **24 minutes**, and its p99 alone is nine times
the configured ceiling.

**And a streamed turn has no total bound at all.** `inference_request_timeout_seconds` is
handed to the SDK as a single float, which `httpx` spreads across connect, read, write and
pool. For a stream, `read` is the gap *between bytes*, so a generation that keeps emitting
never trips it however long it runs. During this sweep a single `max` turn streamed for
**26 minutes** and an `xhigh` turn for 17, and neither was a hang — bytes were arriving
throughout. In production that is a student watching an answer arrive for half an hour with
no ceiling and no honest failure, because §20.5's failure path never fires. It is a second
reason the top of the ladder is not a free choice, and §9 says what was done about it.

**What it costs when it fires.** A grounded turn at `high` whose citations fail
verification regenerates non-streamed. On this evidence that call exceeds the timeout more
often than not; the SDK then retries twice (`inference_max_retries = 2`), so roughly six
minutes are spent before `_regenerate` gives up and §10.12 degrades to an explicitly
uncited answer. The student waits longer **and** gets the worse of the two outcomes — and
because the degradation is the documented terminal state, nothing about it looks like a
fault.

The second fact in that table is a product one rather than a bug: at today's default, half
of academic turns take longer than two minutes end to end, and one in ten takes longer than
four. §5 reports it per language and §9 says what was done about it.

### 3.6 A released citation permanently blocks its own source from ever updating

**Resolved 2026-09-22.** Escalated when this report was written, because the repair was an
architectural decision; the founders granted that authority on 2026-09-22 and it is now
implemented as a general lifecycle mechanism — `eulen/knowledge/lifecycle.py`, migration
`0015`, and `tests/eulen/knowledge/test_lifecycle.py`. The regression test is
`test_a_changed_source_no_longer_fails_when_a_released_answer_cites_it`, and it was
confirmed to fail against the pre-fix code with exactly the violation below. The
description that follows is what was found; §3.6.1 is what was done.

Nothing to do with thinking levels; it surfaced in the sweep's own logs, on a live turn.

**What.** `message_citations.chunk_id` is a real foreign key to `corpus_chunks.id` with no
`ON DELETE` action. Three paths delete chunks outright:

| Path | When | Reachable with a citation present? |
|---|---|---|
| `knowledge/external/materialise.py` | an external source's body changed since it was last materialised | **yes — on the request path** |
| `knowledge/ingestion/batch.py` | a corpus book is re-ingested with changed content | **yes — a corpus book is citable by everyone** |
| `workspace/library.py` | a student deletes their own Library item | **yes — and it fails the removal outright** |
| `chat/ingestion.py` | an attachment is re-ingested | no — guarded by the `READY` short-circuit |
| `workspace/ingestion.py` | a library item is re-ingested | no — guarded the same way |

*(Corrected 2026-09-22: this table first listed three paths and named two of them wrongly.
`chat/ingestion.py` and `workspace/ingestion.py` are guarded by a `READY` short-circuit, so
their chunks are not citable when they delete. The two genuinely exposed replacement paths
are `materialise.py` and `ingestion/batch.py`, and `workspace/library.py` is a third
exposed path of a different kind that the original table missed entirely.)*

The exposed paths can reach a chunk that a released answer already cites. When they do, Postgres
raises `ForeignKeyViolationError: update or delete on table "corpus_chunks" violates
constraint "fk_message_citations_chunk_id_corpus_chunks"`, and the external rung swallows
it as *"An external result could not be materialised; the rung continues."*

**Why it matters.** The student silently loses that source — and loses it on **every later
turn**, because the body will still differ from what is stored, so the delete will fail
again. A source that has ever been cited and has since changed becomes permanently
unusable, and the only trace is a log line that reads like ordinary degradation.

**The schema documented the opposite of what the code does.** The column's own docstring
read: *"Corpus chunks are replaced by re-ingestion rather than deleted, so this constrains
nothing the product actually does."* That is backwards, and it is presumably why the
constraint was written with no `ON DELETE` clause. The docstring is corrected in place to
state what the three paths actually do and to point here; leaving a false claim in the
schema was not an option (§8.8).

**Why it was not fixed here.** Two real guarantees are in tension, and both are decided
elsewhere:

- a citation must stay resolvable, which is what the foreign key is for — §10.12 lets a
  student click through to the exact span;
- superseded text must not stay retrievable, which is what the delete is for — the
  materialiser's own comment says a stale citable paragraph is "exactly the failure §10.12
  exists to prevent".

**Superseding rather than deleting satisfies both**: mark the old chunks superseded, exclude
them from retrieval, keep them resolvable for citations already released. That needs a
column, a retrieval predicate and a decision about how long a superseded chunk is kept —
blast radius well beyond a thinking-level investigation, so it went to the founders with
the options rather than being resolved inside that change (§8.8).

#### 3.6.1 What was implemented, once the authority was granted

`eulen/knowledge/lifecycle.py` owns two operations, because the paths above have two
different intents and collapsing them would have been the narrow patch this explicitly is
not:

- **`supersede(document_id)`** — for a document whose text was replaced. Sets
  `corpus_chunks.superseded_at`, deletes the chunk's embeddings so the ANN index carries
  nothing that can never be returned, and leaves the row. Idempotent, and it does not
  restamp an earlier retirement.
- **`purge(document_id)`** — for a student removing their own content. Deletes the chunks
  *and* their citations, because the request is that the content stop existing and a
  retention guarantee must not outrank a student's claim on their own material. This path
  previously failed outright when anything had cited the item.

**Retrieval and resolution are deliberately given different answers**, which is what lets
both guarantees hold at once. `ranking.eligible()` — the function whose docstring already
promised to hold "every predicate that decides whether a chunk may be returned at all" —
gained `superseded_at IS NULL` on the same parameterless terms as the licence gate, and the
visual arm's page-to-chunk resolution gained it separately because that path does not pass
through `eligible()` and supersession is a fact about a chunk rather than its document.
`corpus.chunk_texts()` and the citation renderer are untouched: they read by chunk id and
answer "what did this citation point at", which does not change when the document moves on.

**Retention** is `lifecycle.sweep()`, run daily by `knowledge/jobs.py` on the scheduled
queue. It deletes superseded chunks past a 30-day horizon **that no citation references**;
a cited chunk is kept for as long as its citation exists, whatever its age. The horizon
exists because a citation is written after its turn finishes streaming, so a document
re-ingested mid-turn briefly has retired chunks nothing references yet.

This is the discipline `corpus_chunks` already stated for `quality_flags` — *flag rather
than delete; resolve at the retrieval boundary* — applied to a chunk's lifetime instead of
its quality.

### 3.7 Four harness defects, recorded because each could have spoiled the evidence

Not production code, but each would have produced a confident wrong answer or destroyed
good evidence:

- **Judges were truncated at `max_tokens` before their JSON.** Reasoning tokens count
  against `max_tokens` on this route, so a judge running at `medium` effort spent a 1,600
  allowance thinking and the reply ended mid-object. Three of six validation judgments
  failed. Raised to 6,000 (a ceiling, not a budget — only produced tokens are billed) and
  a truncated reply is now an explicit error rather than a parse failure of unknown cause.
- **A judge occasionally returns one fewer `key_hits` boolean than the key has elements.**
  Coverage is computed over what was returned, with the count recorded beside it. Padding
  with `false` would invent a miss the judge never reported; padding with `true` would
  invent a hit.
- **The statistics tool was reading raw rows instead of deduplicated ones.** An earlier
  patch aborted partway and the import it needed never landed, so a turn that failed in the
  outage and succeeded on retry would have been counted twice in every arm mean — with the
  failed attempt contributing no tokens, no cost and no answer. Caught before any reported
  number came from it.
- **`_already_done` counted a unit unfinished if it held *any* failed row**, including one
  superseded by a successful retry. The failed rows are deliberately kept as the record of
  the outage, so this reported 47 complete units where the truth was 153. Resuming on that
  would have re-run about 108 units of perfectly good evidence at real provider cost. It
  now deduplicates before judging completeness — which is the same rule every other reader
  of the file uses, and should have been from the start.

## 4. How the measurement was made

`PREREGISTRATION.md` is the authority and was written before any arm ran; §12a records the
one instrument change made afterwards, what prompted it, and what was deliberately *not*
changed. The short version:

- **Seven arms**, one per accepted wire value, `none` included as a reference and excluded
  from selection.
- **The production turn path.** `TurnRunner.prepare` and `TurnRunner.run` — the same two
  calls `chat/router.py` makes for a live request. Same classifier, same descent through
  §10.1.1's hierarchy, same assembler, same §10.12 citation enforcement, same metered
  reservation and settlement against real buckets. One method is overridden, and it is
  overridden to pin the effort.
- **Eighteen scenarios, three dependent turns each, authored once and rendered in English
  and Arabic as the same task.** Twelve carry the decision; six are held out. Every turn
  carries a **key** (what a correct answer must contain) and **traps** (the plausible wrong
  answers), both fixed before any arm ran — which is what makes "correctness" a measurement
  rather than an impression of fluency.
- **Arms interleaved under a recorded seed**, never blocked, so time of day, provider load
  and prefix-cache residency are balanced across arms rather than confounded with them.
- **Three blinded judgment sources, independent of each other**, one of which is the
  tested model itself. No conclusion rests on that judge alone: the ranking is recomputed
  without it as a robustness gate, and answer length is regressed against score per judge
  to test for the one bias that would not be uniform across arms. The panel was amended
  mid-run by founder decision (§4a).
- **Scenarios, not turns, are the bootstrap resampling unit**, because the second turn of a
  conversation argues with the first and the two are not independent observations.

### 4a. What the provider outage changed

The run was interrupted twice. First at 121 of 504 turns, when the DeepInfra account
reached its **user-set spending limit**; later, near the end, when **Redis stopped** and
the remaining units failed on `ConnectionError` rather than on anything the provider did.
Both are infrastructure, both fell across arms indiscriminately because arms are
interleaved, and both are recorded in `runs/primary.jsonl` rather than smoothed over. The
first one is the one that changed the design. The refusal is a `402` naming the limit, and it landed on every arm at
roughly the same rate — 8 to 12 failed turns each — precisely because arms are interleaved
rather than blocked. That is what an interleaved design buys: an outage becomes a gap in
the evidence instead of a bias in it. The failed turns are kept in `runs/primary.jsonl` as
`provider_unavailable` rows, the resume logic was corrected so a unit holding a failed turn
is **retried rather than counted as done**, and `deduplicate` keeps a retried turn from
being counted twice.

Put to the founder with the measured options and the remaining budget, three decisions came
back (`PREREGISTRATION.md` §12b records them in full):

1. **The panel changed.** No DeepInfra credit on `anthropic/claude-sonnet-5`. Judge C is an
   **independent Claude sub-agent launched inside the working session**, blinded through
   `tools/thinking_subagent.py`: it receives the same system prompt and rubric the other two
   judges receive, byte for byte, with opaque candidate ids, no arm identity, no ordering by
   arm and no token or latency figures. The id-to-arm map stays in a manifest no sub-agent
   is given.

   Judge B was re-selected by **measurement**, not from a price list
   (`eval/thinking/judge_selection.json`). Four candidates scored real items already judged
   by the two superseded judges; a second probe re-ran the survivors against the Sonnet
   composite **alone**, because the first probe's reference contained a Qwen model and
   would have favoured Qwen candidates. `nvidia/NVIDIA-Nemotron-3-Super-120B-A12B` failed
   to produce a parseable judgment on 8 of 8 items and was eliminated outright;
   `openai/gpt-oss-120b` answers a trivial prompt in 1.9 s but did not finish 24 real judge
   prompts in 25 minutes, and a judge that cannot complete 504 judgments is not a
   candidate. **`Qwen/Qwen3-235B-A22B-Instruct-2507`** was selected: zero parse failures
   across all 32 measured calls, 11–15 s per judgment, $0.24 for the whole panel, and —
   the thing that mattered most for a corpus that is half Arabic — closer agreement with
   the independent reference on **Arabic** (0.597) than on English (0.896). The candidate
   with the best raw agreement, `Qwen/Qwen3.5-35B-A3B` at 0.093, did not win: that figure
   came from the probe whose reference shared its family, and at n = 8 the spread between
   the candidates sits inside the noise of a mean absolute deviation. Reliability and
   throughput, measured over 32 calls rather than 8, decided it.
2. **Judge C scores a stratified subsample** — 24 items per arm, 12 per language per arm —
   because a sub-agent judging 504 answers is a context problem rather than a cost one. That
   is exactly what a third rater is for: reliability, and the robustness gate.
   `eval/gold/v1/validation/` established this repository's Arabic judge gate the same way,
   with a second rater over 40 of 212.
3. **There is no cost ceiling.** The founder's answer to §10 step 4 was *"No ceiling —
   quality decides alone."* Cost is measured and reported in full, and its tier-COGS
   consequence is stated, but it does not gate the selection.

The 93 judgments from the superseded panel are kept in
`judgments/primary-superseded-panel.jsonl` and read by nothing. They are what validated the
instrument — they are why §12a's rubric tightening happened at all — and deleting evidence
because it was paid for under an earlier plan would be the wrong kind of tidy.

---

<!-- §5 onward: results, economics, Pareto analysis, the founder decision, the selected
     level, the production configuration. Written from statistics-primary.json and
     statistics-holdout.json. §12 below is written and does not depend on them. -->

## 5. Results

**504 production turns, 72 per arm, every scenario × language × arm cell paired.** Plus 252
held-out turns, 36 per arm. 1,173 primary judgments from three independent sources, 503 on
the held-out split.

| Arm | composite | 95% CI | EN | AR | **held-out** | key coverage | halluc. | reasoning tokens | share of output |
|---|---|---|---|---|---|---|---|---|---|
| `none` | 3.115 | 2.86–3.41 | 3.269 | 2.961 | 2.956 | 0.712 | 0.111 | 0 | 0% |
| `minimal` | 3.333 | 3.12–3.55 | 3.358 | 3.308 | 3.257 | 0.770 | 0.104 | 2,063 | 69% |
| `low` | 3.277 | 3.05–3.53 | 3.405 | 3.152 | 3.172 | 0.737 | 0.099 | 1,898 | 66% |
| `medium` | 3.322 | 3.12–3.54 | 3.411 | 3.232 | 3.303 | 0.775 | 0.083 | 2,024 | 67% |
| **`high`** ← default | 3.283 | 3.07–3.51 | 3.330 | 3.237 | 3.260 | 0.768 | 0.083 | 4,723 | 86% |
| `xhigh` | 3.403 | 3.22–3.59 | 3.411 | 3.395 | 3.306 | 0.795 | 0.076 | 6,525 | 87% |
| `max` | 3.369 | 3.17–3.57 | 3.378 | 3.360 | 3.438 | 0.785 | 0.111 | 6,572 | 88% |

### 5.1 The falsification gates

| Gate | Result | |
|---|---|---|
| Krippendorff's α, three-judge subsample | **en 0.392 / ar 0.481 / pooled 0.445** | **FAILS** on English against the 0.40 floor |
| Composite/length ρ per judge | 0.060 / 0.042 / 0.224 | passes — no verbosity bias |
| Completion per arm | ≥ 0.986 | passes |

**§11 is unambiguous about what a failed α means: no arm ranking derived from the judges is
reportable, and the run says so rather than naming a winner.** English misses by 0.008. A
floor that can be cleared by choosing when to stop looking is not a floor — and at n = 132
this figure read 0.407, passing, before settling at 0.392 on the full 168. The earlier
reading was reported and then corrected; both are in the record.

**The disagreement has a shape, and it is not noise in three directions.** Judges A
(`DeepSeek-V4-Flash-0731`) and C (the Claude sub-agent) agree closely — Spearman 0.811,
mean difference **−0.004**, means 3.118 and 3.122. Judge B (`Qwen3-235B`) sits 0.58 above
both. The α over the A/B pair alone (0.325) is largely measuring that single offset, which
a paired arm comparison cancels exactly. That is an argument for a different reliability
statistic **in a future run**, not a reason to substitute one here (`PREREGISTRATION.md`
§12d).

### 5.2 What the comparisons say

Every preregistered comparison is null after Holm correction, on both splits:

| vs `high` | primary | held-out | Holm p (primary) |
|---|---|---|---|
| `minimal` | +0.050 | −0.004 | 1.000 |
| `low` | −0.009 | −0.089 | 1.000 |
| `medium` | +0.038 | +0.042 | 1.000 |
| `xhigh` | +0.120 | +0.046 | 1.000 |
| `max` | +0.086 | +0.178 | 0.368 |

**The decision rule, run mechanically, selected `xhigh`** — through §10 step 4(ii)'s
difficult-case clause: +0.322 over `low` on the hardest tercile (n = 24), Holm p = 0.044,
and with no cost ceiling nothing held it back.

**The held-out split refutes it.** `xhigh`'s advantage over `high` falls from +0.120 to
+0.046 out of sample — a 60% shrinkage, and the classic signature of a result fitted to the
set that produced it. Judge C, which had no part in the selection, ranks `xhigh` **fourth of
six**. This is exactly what the held-out design exists to catch, and it caught it.

### 5.3 Per language

English and Arabic agree on the shape: no arm materially separates. The largest
per-language gap against `high` is `xhigh` in Arabic (+0.158) and `medium` in English
(+0.082) — both inside δ, neither significant. §22.1's equality holds as a *quality* matter;
§6 shows it does not hold as a *cost* matter.

*(The held-out split carries no α: judge C scored only the primary subsample, so no
three-judge items exist there. Its role is confirmation under the same A+B deciding panel,
which is what §10 step 7 asks of it.)*

## 6. Economics

| Arm | $/turn | $/conversation | settled credits | absorbed vs the 3.70 charge | p50 | p90 |
|---|---|---|---|---|---|---|
| `none` | 0.000514 | 0.001542 | 2.95 | 0.00 | 43 s | 76 s |
| `minimal` | 0.000908 | 0.002725 | 5.22 | 1.52 | 98 s | 162 s |
| `low` | 0.000855 | **0.002565** | 4.91 | 1.21 | 85 s | 178 s |
| `medium` | 0.000925 | 0.002776 | 5.32 | 1.62 | 87 s | **133 s** |
| **`high`** ← default | 0.001314 | 0.003943 | 7.55 | **3.85** | 111 s | 271 s |
| `xhigh` | 0.001655 | 0.004964 | 9.51 | 5.81 | 163 s | 409 s |
| `max` | 0.001672 | 0.005016 | 9.61 | 5.91 | 139 s | 488 s |

**Every arm costs more than it charges.** §18.3 prices a Medium message at 2.5 credits plus
`w_aux`'s 1.2; at the production default a turn settles at 7.55 and §18.6 absorbs 3.85 —
more than the entire charge. The credit is *defined* as the cost of one Low-reasoning
message at an assumed 800-in/700-out shape; real academic turns at the default produce
5,293 output tokens. **This is §18.1's recalibration trigger, reported and not acted on:
§18.3's weights are founder-decided and nothing here touches them.**

> **Acted on, 2026-09-22 — and the sign of this finding has flipped.** The founders granted
> the authority and the credit model was re-derived from 648 measured turns
> (`eval/economics/REPORT.md`). The diagnosis above was right about the cause and wrong
> about its size in one direction: the peg was **4.25×** too low, not merely low — but the
> *weights* were about **twice** too high, because the assumed 2.5× and 6× multipliers
> scaled the whole turn with the dial when only the output grows.
>
> The two errors were pulling against each other, and correcting both reverses this
> paragraph. At the re-pegged unit a default-dial turn is charged 2.1075 credits =
> **$0.001855** and costs **$0.001558**: it now charges more than it costs, by the
> 1.19× margin §6 of that report derives. Every arm in the table above is likewise covered,
> and every dial consumes its window at the same rate.
>
> The table itself is unchanged and still correct — those are dollars and seconds, not
> credits, and nothing repriced them. What is superseded is only the credit arithmetic in
> this paragraph.

**Arabic costs more than English at the same setting** — **1.04× to 1.37×** across the
seven arms, while §18.3's weights are language-blind. §22.1 makes the languages equal as a
product commitment; nothing had measured what that commitment costs.

> **Correction, 2026-09-22.** This paragraph first read "1.33× at `none`, 1.44× at `high`,
> 2.03× at `xhigh` — and the gap widens with the dial". **Every one of those three figures
> was wrong and the trend claim was unsupported.** They were arithmetic done by hand while
> writing this section, not output of `tools/thinking_report.py`, and they did not match
> the rows they claimed to summarise. The measured values are `none` 1.24, `minimal` 1.15,
> `low` 1.27, `medium` 1.24, `high` 1.04, `xhigh` 1.37, `max` 1.30 on the primary split;
> the ratio does not increase along the dial, and the largest is at an arm the product does
> not use. The durable fix is that `economics()` now emits `by_language` per arm, so the
> figure is regenerated with the statistics rather than transcribed — see
> `statistics-primary.json` and `statistics-holdout.json`. The error is recorded here
> rather than silently overwritten because it was quoted into a founder directive before it
> was caught.

**Per-tier projection.** The charge does not move with the arm, so turns per window are
identical across arms; what moves is COGS. At the default, one fully exhausted window costs
**$0.104** (Idle 5h), **$0.260** (Mach 5h), **$0.623** (Escape 5h).

## 7. Pareto

Frontier over composite, $/conversation and p90 latency: **`none`, `minimal`, `low`,
`medium`, `xhigh`**. `high` and `max` are dominated.

The quality axis inherits §5.1's failed gate, so the frontier is **not** a quality claim.
What holds with no judge involved: **`medium` costs 30% less than `high` and is twice as
fast** ($0.002776 vs $0.003943; p90 133 s vs 271 s).

## 8. Founder decisions obtained

Three, all recorded verbatim in `PREREGISTRATION.md` §12b and §12e.

1. **Panel and budget (§12b).** No DeepInfra credit on `anthropic/claude-sonnet-5`; the
   third judgment source is an independent Claude sub-agent launched in-session; judge B
   re-selected on measured suitability; $10 ceiling on additional spend.
   **Actual spend: under $2.**
2. **Cost ceiling (§10 step 4).** *"No ceiling — quality decides alone."*
3. **The production default (§12e).** **Keep `MEDIUM` → wire `high`. `LADDER` unchanged. No
   entitlement ceiling moves.** The recommendation on the table was `LOW` → wire `medium`;
   it was not taken. The trade shown was +68% Idle headroom and half the latency against
   +18% COGS per exhausted window.

## 9. The production configuration

**`DEFAULT_REASONING_TEMPERATURE = ReasoningTemperature.MEDIUM`, resolving through `LADDER`
to wire `high`. Unchanged — and now measured rather than assumed, which is the difference
between a default and a decided default.**

That is the whole of the level decision in code: nothing to change. What changed is
everything the investigation found *around* it.

| Change | Was | Now | Why |
|---|---|---|---|
| `tokens.UNCOUNTED_KEYS` | counted `reasoning_content` | excludes it | the route discards it; +323% estimate error (§3.1) |
| `agent/tasks.py` | `effort_for(AGENT_TASK, None)` | `TASK_TEMPERATURE` | raised, and leaked the reservation (§3.2) |
| `generations.usage_reasoning_tokens` | absent | migration 0014 | nothing recorded what a level cost (§3.3) |
| `TurnRunner.effort` | three call sites | one method | the row must match the wire (§3.4) |
| `inference_request_timeout_seconds` | 120 s | **600 s** | sat below the median of the calls it bounded (§3.5) |
| `inference_stream_deadline_seconds` | *did not exist* | **900 s** | a streamed turn had no total bound; one ran 26 minutes (§3.5) |

Both timeout values are derived from the measured distribution **at the production
default**, and both must be re-derived if that default ever moves. 600 s covers p99 of a
`high` turn and would have failed 1 of 72 measured turns; 900 s would have failed none at
the default and 2 of 504 overall.

**The two values above are the ones this sweep decided, and neither is current.** The output
bounds were doubled on 2026-11-05 (16,000 / 64,000 / 96,000 / 128,000 tokens by wire effort),
which is what the deadlines now follow: `inference_request_timeout_seconds` is **1,200 s**, and
a stream is bounded by its own rung's deadline — **1,600 / 2,400 / 3,200 s** at wire `medium`,
`high` and `max`, with 1,800 s as the fallback for the internal rung. `config/base.py` is the
record; §3.5's measurements are unchanged by any of it.

**§3.6 is no longer open.** It was escalated when this report was written and the
architectural authority was granted on 2026-09-22; superseding is implemented as a general
lifecycle mechanism (`eulen/knowledge/lifecycle.py`, migration `0015`), and the regression
test was confirmed to fail against the pre-fix code. See §3.6.1.

## 10. Verification

| Suite | Result |
|---|---|
| `tests/eulen/inference/` | 222 passed |
| `tests/eulen/chat/`, `tests/eulen/agent/` | 199 passed |
| `tests/eulen/data/`, `tests/eulen/accounts/` | 1066 passed |
| `ruff check` | clean |
| `ruff format --check` | clean on every file this work touched |
| `mypy --strict` | clean, 482 source files |

Migration 0014 is covered by the repository's existing migration suite (14 tests), which
round-trips every revision's `upgrade()` and `downgrade()` and runs `alembic check` to
confirm the ORM models and the schema still describe the same database.

New tests, each pinning something this run found:

- **The stream deadline fires** on a provider that accepts a request and never answers, and
  leaves a normal stream untouched (`test_client.py`).
- **The reasoning breakdown** is persisted when reported, stays **null** when not, and is a
  breakdown of the output count rather than an addition to it — if that last one ever
  fails, the same tokens are being billed twice (`test_reasoning_accounting.py`).
- **The recorded effort equals the effort on the wire**, through the real request.
- **An AST walk over every `effort_for(...)` call in `eulen/`**, which is what would have
  caught §3.2 — a unit test of `effort_for` could not have, because `effort_for` was
  behaving exactly as specified. What was wrong was the call.
- **A live test** pinning the fact that the route does not count `reasoning_content`, so a
  provider-side change becomes a red test rather than a silent regression.

## 11. Reproducing this

```
uv run --env-file .env python -m tools.thinking_effort   --split primary
uv run --env-file .env python -m tools.thinking_judge    --split primary
uv run          python -m tools.thinking_subagent emit   --split primary \
    --exclude-scenario bio-biofilm-nanodecoy \
    --exclude-scenario med-nafld-mafld \
    --exclude-scenario epi-covid-periodicity
#   ... launch the sub-agents on the emitted batches ...
uv run          python -m tools.thinking_subagent ingest --split primary
uv run          python -m tools.thinking_report          --split primary
```

Every seed is recorded in the output files. `runs/*.jsonl` holds every turn including the
failed ones, `judgments/*.jsonl` every judgment including the superseded panel's, and
`statistics-*.json` every number in §5 onward. The judge packets are gitignored because
`emit` rebuilds them byte for byte; the manifest and the sub-agents' raw scores are
committed because nothing else can produce them.

## 12. What this does not establish

Stated plainly, because a measurement is only as useful as the reader's knowledge of where
it stops.

**The corpus is eighteen scenarios, not a workload.** They are hard, they are bilingual,
they are dependent across turns and every one carries a key fixed in advance — but they are
authored, and Eulen has no real traffic yet. A production mix will contain far more short,
easy turns than this set does, and the arms may separate differently there. The set
measures *regression and difficulty* on academic work; it does not estimate the
distribution of real student questions.

**Four scenarios ground on a corpus of open-access papers, not on course material.** That
is `eval/gold/v1`'s own stated gap (its README says so), inherited here. The grounded turns
exercise §10.1.1's descent and §10.12's verification for real; they do not exercise them
against the book library, which does not exist yet.

**Latency is measured under a balanced 8-concurrent load, not in isolation.** Arms are
interleaved under one shuffled order, so the comparison *between* arms is unbiased — every
arm meets the same distribution of provider load and time of day. The absolute figures
describe an 8-concurrent operating point rather than a lone request, and §5 carries a
separate serial measurement for the absolute reference.

**One `max` turn streamed for 31 minutes, and this run cannot say whether it was generating
or stalled.** Bytes were arriving throughout, so `httpx`'s read timeout never fired; from
outside the process a very slow generation and a silently stalled stream look identical.
That ambiguity does not change the consequence for a student, or the fix, which is why §3.5
treats it as one finding rather than two.

**Judge C scored a stratified subsample, not every item.** 24 items per arm, 12 per
language. That is enough to establish reliability and to check the selection against a
judge that had no hand in making it; it is not enough to rank the arms on its own, and the
report does not use it that way.

**`language_quality` did not discriminate.** It came back at or near the top for
essentially every answer in both languages, including Arabic answers that drift into
colloquial register on an academic question. That register drift is **not** a defect —
`AIMWARE_VOICE.md` §5.7 decides that the model mirrors the student's dialect and reserves
formal MSA for Eulen's own authored interface strings — but it does mean the rubric's
language dimension contributed almost no variance, and any conclusion about Arabic quality
rests on the other six dimensions rather than on that one.

**Council and Deep Research were not swept.** Both read the same dial
(`effort_for(Purpose.COUNCIL_*, dial)`, `effort_for(Purpose.DEEP_RESEARCH_*, dial)`), so the
selected level propagates to them, and both are multi-call fan-outs where a per-call cost
change multiplies. The chat turn is what the default governs and what the traffic will be;
the two premium surfaces inherit the choice without having been measured at it.

**The provider outage split the run in two.** 121 turns were generated before the account
reached its spending limit and the rest afterwards, on a fresh scratch database. Arms are
interleaved within each phase and the outage fell evenly across arms, so nothing is
confounded with the arm — but the two phases are hours apart, and provider-side behaviour
in between is not something this run controlled.

**Every number here is one provider, one model, one week.** DeepInfra's `reasoning_effort`
semantics are not a published contract; `eval/thinking/route_contract.json` is a
measurement of what the route did on 2026-09-19 and 2026-09-20. The live tests in
`tests/eulen/inference/test_live_provider.py` are what turn a change in that behaviour into
a red test rather than a silent drift.
