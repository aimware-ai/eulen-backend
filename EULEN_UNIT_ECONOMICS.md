# Eulen — Unit Economics Model

**Status: `AIMWARE_CONCEPT.md` Open Risk #4 is now CLOSED — see §11 for the final decision
record.** §1–§10 below are this model's original build-out, kept intact for the method and
reasoning they document, but their specific numbers have been superseded by an executable
simulation package (`economics/`) and real external benchmark research; §11 says exactly what
changed and why, and is the section to read for the numbers actually in effect. Built step by
step from three research passes: `doc/USAGE_LIMIT_RESEARCH.md` (enforcement algorithm + first cost
model), `doc/INFERENCE_PROVIDER_COMPARISON.md` (real bridge-phase provider pricing), and
`doc/USAGE_FORECASTING_METHODOLOGY.md` (usage-distribution and worst-case methodology), then
finalized against `doc/COMPARABLE_USAGE_BENCHMARKS.md` (real comparable-product usage benchmarks)
and the founder's own explicit decisions on safety margin, overage markup, and migration strategy.

**Read this first if you only read one thing:** §11. Everything before it is the derivation this
document originally used to get there; the numbers stopped there, but the reasoning in §1–§9 does
not need to be re-read to trust §11's conclusions — it's cited from there, not repeated.

---

## §0. What changed, and why it matters before you read the numbers

`USAGE_LIMIT_RESEARCH.md`'s original worked example priced a message by amortizing a **self-hosted
RunPod A100 GPU pod** over an assumed duty cycle — the right method for Eulen's long-term,
`[DECIDED]` architecture (Qwen3.8-Max-27B, self-hosted on RunPod), but necessarily a rough proxy,
because no real throughput benchmark exists yet for Eulen's actual fine-tuned checkpoint.

This document instead prices a message using **DeepInfra's real, published, per-token API rate
for DeepSeek-V4-Flash-0731** — the bridge-phase provider `doc/INFERENCE_PROVIDER_COMPARISON.md`
recommended (§4.2 of that document) for development and Eulen's first production period, before
the Qwen fine-tune is trained and validated.

**The result is not a small difference.** DeepInfra's real per-token rate works out to
**roughly 16× cheaper per message** than the RunPod self-hosted proxy estimate. This is a genuine
economic finding, not noise, and it has a real mechanism behind it, explained in §1.4 — but the
practical implication is: **the two phases of Eulen's life will very plausibly have real inference
costs that differ by more than an order of magnitude**, and treating the bridge-phase numbers in
this document as permanent would be a mistake in the opposite direction (too generous) from
treating the old RunPod proxy as reality (too conservative). §7 addresses how to handle the
transition without a jarring limit cut when Eulen migrates to self-hosted Qwen.

---

## §1. The real inference cost of an Eulen interaction

### 1.1 The priced input

**Observed** — `doc/INFERENCE_PROVIDER_COMPARISON.md` §2.3, sourced from OpenRouter's live
provider telemetry (2026-08-19): **DeepInfra serving DeepSeek-V4-Flash-0731 at $0.08/M input
tokens, $0.18/M output tokens**, 97.43% measured uptime. This is the recommended bridge-phase
provider/model combination (`INFERENCE_PROVIDER_COMPARISON.md` §4.2).

### 1.2 The still-unavoidable assumption: how big is a message

No real Eulen traffic exists yet, so the token count per message is necessarily **ASSUMED**, not
observed — this is the one input in this section that cannot be sourced, only stated plainly as a
placeholder. Carrying forward the same starting assumption as the earlier research
(`USAGE_LIMIT_RESEARCH.md` §4.3, Step 1) for continuity: a baseline Low-reasoning message is
**ASSUMED 800 input tokens + 700 output tokens = 1,500 total tokens**.

### 1.3 The calculation

```
cost(message) = (input_tokens / 1,000,000 × input_price) + (output_tokens / 1,000,000 × output_price)
             = (800 / 1,000,000 × $0.08) + (700 / 1,000,000 × $0.18)
             = $0.000064 + $0.000126
             = $0.00019 per Low-reasoning message
```

**This is the new baseline unit cost — call it $0.00019/message.** Compare to the old RunPod-proxy
estimate of $0.003/message (`USAGE_LIMIT_RESEARCH.md` §4.3, Step 1): a **~15.8× reduction**.

### 1.4 Why the two numbers are this different — a real mechanism, not an error

**Inference.** The RunPod estimate priced a *dedicated GPU pod Eulen would own and pay for
whether it's busy or not* — its cost is dominated by the assumed duty-cycle discount (§2.1 of
`USAGE_LIMIT_RESEARCH.md`: "spiky, low-concurrency workloads... run 3x to 5x worse than published
peak throughput"), because a single company's own traffic, especially pre-launch, rarely keeps a
dedicated GPU busy. DeepInfra's price, by contrast, is a **shared, multi-tenant serving price** —
DeepInfra pools demand across every customer running DeepSeek-V4-Flash through them, keeping their
own GPUs busy at a utilization Eulen alone could not achieve at launch scale. This is precisely
the economic case for using a managed provider during a bridge phase: **the provider's scale
absorbs the utilization risk a young, low-traffic product would otherwise pay for directly.**
This is *not* evidence that self-hosting on RunPod is a mistake long-term — at real scale (many
thousands of concurrent users keeping a dedicated pod genuinely busy), the self-hosted economics
improve substantially and can plausibly beat a managed provider's margin — it is evidence that
**the bridge-phase strategy the founder already chose is doing real economic work, not just
buying time.**

---

## §2. Cost of different Eulen action types

### 2.1 Method: proportional credit weighting, re-pegged to the new baseline

Same method as `USAGE_LIMIT_RESEARCH.md` Part 3.2 — `credit_cost(action) = real_cost(action) /
baseline_unit_cost` — re-run with the new $0.00019 baseline. Multipliers for Medium/High reasoning
carried forward unchanged (ASSUMED, same as before — no better data exists yet): Medium ≈ 2.5×
Low's token volume, High ≈ 6×.

### 2.2 The recomputed table

| Action | Cost basis | Cost estimate | Basis label | Credit weight (new baseline) | Credit weight (old baseline, for comparison) |
|---|---|---|---|---|---|
| **Low-reasoning message** | DeepInfra, §1.3 | $0.00019 | **Observed** price; **ASSUMED** token count | **1** | 1 |
| **Medium-reasoning message** | Same, ASSUMED 2.5× tokens | $0.000475 | **Observed** price; **ASSUMED** multiplier | **2.5** | 2.5 |
| **High-reasoning message** | Same, ASSUMED 6× tokens | $0.00114 | **Observed** price; **ASSUMED** multiplier | **6** | 6 |
| **Web search call** | Tavily/Brave, `ACADEMIC_SOURCE_RESEARCH.md` §4.2 | ≈$0.006 | **Observed** API price | **≈32** | ≈2 |
| **Attachment processing** | Firecrawl, `ACADEMIC_SOURCE_RESEARCH.md` §4.1 | ≈$0.016 | **Observed** per-page price; **ASSUMED** page count | **≈84** | ≈5 |
| **Deep Research (Elicit-backed)** | Elicit Pro seat amortized, `ELICIT_RESEARCH.md` §10 | ≈$0.49 | **ASSUMED** entirely — no per-call Elicit price exists | **≈2,579** | ≈165 |
| **Council deliberation** | 5× High-reasoning-equivalent | ≈$0.0057 | **ASSUMED** agent count | **≈30** | ≈30 |

### 2.3 The finding this table surfaces, unprompted but important

**Inference.** Web search and attachment processing didn't get cheaper — their real dollar cost
is unchanged (they're priced by third-party APIs unrelated to which LLM provider Eulen uses for
chat). What changed is the *baseline* they're measured against. **This means credit-weight ratios
are only meaningful relative to whatever baseline action is currently cheapest** — as Eulen's own
inference cost changes (bridge phase → native RunPod phase, or any future provider switch), every
non-chat action's *relative* credit cost will swing, even though its *real dollar cost* didn't
move. Two practical implications: (1) **internal cost accounting should track real dollars per
action, not credits, as the source of truth** — credits are a user-facing abstraction, not the
ledger Eulen's own margin math should run on; (2) **a "1 credit = 1 cheap chat message" peg
produces very large numbers for expensive actions** (Deep Research at ~2,600 credits is not a
typo) — worth considering, purely as a UX/presentation question and not a math one, whether
user-facing credit units should be rescaled (e.g., "1 credit = 100 baseline messages") so the
numbers feel human-scaled rather than technically accurate but visually alarming. This is a
product-copy decision, not resolved here.

### 2.4 A finding that holds regardless of which baseline is used

**Inference.** At *either* baseline (old RunPod-proxy or new DeepInfra), Deep Research is roughly
**400–500× more expensive per call than an ordinary Low-reasoning message.** This ratio is stable
because it comes from Elicit's own external pricing, not from Eulen's chat-inference cost — which
is exactly why §5 below finds Deep Research structurally unaffordable on Idle's budget under
either cost basis. This is a robust finding, not an artifact of which provider is priced.

---

## §3. A realistic expected-usage distribution

Full methodology in `doc/USAGE_FORECASTING_METHODOLOGY.md` Part 7.1 — summarized and applied here.

**Recommended construction, three layers, none of them a guess:**

1. **Shape:** heavy right-skewed (log-normal/Pareto-tailed), **not** normal. Sourced P95:P50
   ratios across every comparable product category run 6–17× (Enterprise SaaS) to 17× (enterprise
   coding-assistant P95 developers vs. P50) — **recommend an 8–15× P95:P50 ratio as Eulen's
   starting assumption**, the Enterprise SaaS band, chosen over more extreme social-platform
   ratios (70–550×) because Eulen's actions are bounded per-session in a way open-ended social
   posting isn't.
2. **Baseline volume:** anchor to the NBER/OpenAI-measured ChatGPT population average of **~3.7
   messages/user/day** (`USAGE_FORECASTING_METHODOLOGY.md` §3.1) as an outside-view floor for a
   general AI chat product — explicitly **not** Eulen's expected median, since a study-specific
   tool plausibly runs both higher during active use (secondary-sourced: "students spend 27% more
   time per session than working professionals") and near-zero between terms.
3. **Seasonal shape:** apply the one credible academic-calendar-specific signal found — a
   Quizlet/Google Trends study showing exam-prep search activity climbing **128–141% in the 30
   days before an exam**, consistent across four measured academic years
   (`USAGE_FORECASTING_METHODOLOGY.md` §3.2) — as the demand curve's shape across a term, not flat
   usage.

**This is provisional by design.** Recalibrate against real data at the same trigger point
`USAGE_LIMIT_RESEARCH.md` §4.2 already proposes: the first 30 days of production traffic, or the
first 1,000 active users, whichever comes first.

---

## §4. Conservative worst-case cost per user

**This is the easy half, and it's already solved by the enforcement design itself — not something
this document needs to forecast.**

Because Eulen hard-blocks on token-bucket exhaustion (`AIMWARE_CONCEPT.md` §4.8.3,
`USAGE_LIMIT_RESEARCH.md` Part 1.4), the maximum possible cost any single user can generate in a
window is a **closed-form number**, not a probabilistic estimate:

```
worst_case_cost(user, window) = credits_allowed(window) × cost_per_credit
```

There is no scenario — however adversarial — where one user's cost exceeds this figure, short of a
bug in the enforcement mechanism itself (a correctness/security question, out of scope here). This
is exactly why §6 below (the aggregate case) is where the real modeling work has to happen — see
§6.4's direct answer to which risk actually dominates.

---

## §5. Sustainable 5-hour and 5-day token-bucket allowances

> **Superseded for numeric purposes — see §11.** The hand-calculated figures below
> were this document's first pass, before the executable `economics/` simulation
> package existed and before real external comparable-product benchmarks were
> researched (`doc/COMPARABLE_USAGE_BENCHMARKS.md`). The calculation *method* here
> is still correct and worth reading; the specific numbers are not the final ones —
> §11 has those, and explains what changed and why.

### 5.1 Target budget ceilings — still ASSUMED, unchanged from the prior pass pending real figures

| Tier | Assumed target | Assumed monthly COGS ceiling |
|---|---|---|
| Idle (free) | ASSUMED flat ceiling: **$1.00/user/month** | $1.00 |
| Mach ($10/mo) | ASSUMED **75% target gross margin** | $2.50 |
| Escape ($30/mo) | ASSUMED **80% target gross margin** | $6.00 |

### 5.2 Monthly credit budget, at the new $0.00019/credit baseline

```
credits(tier) = COGS_ceiling(tier) / cost_per_credit
```

| Tier | Monthly COGS ceiling | Monthly credit budget (new) | Monthly credit budget (old, for comparison) |
|---|---|---|---|
| Idle | $1.00 | $1.00 / $0.00019 ≈ **5,263 credits** | 333 |
| Mach | $2.50 | $2.50 / $0.00019 ≈ **13,158 credits** | 833 |
| Escape | $6.00 | $6.00 / $0.00019 ≈ **31,579 credits** | 2,000 |

Tier multipliers are unchanged by the baseline shift (they're ratios of the same ASSUMED margin
targets): **~2.5× Mach vs. Idle, ~6× Escape vs. Idle** — consistent with
`AIMWARE_CONCEPT.md` §4.6's "usage-window multiplier that scales up per tier."

### 5.3 Split across the 5h/5d dual window

Same split methodology as before (`USAGE_LIMIT_RESEARCH.md` §4.3, Step 4): 5-day window = 1/6 of
the monthly budget (a sizing anchor, not six discrete resets); 5-hour window = ~45% of the 5-day
window's credits.

| Tier | 5-day window (credits) | 5-hour window (credits) |
|---|---|---|
| Idle | 5,263 ÷ 6 ≈ **877** | 877 × 0.45 ≈ **395** |
| Mach | 13,158 ÷ 6 ≈ **2,193** | 2,193 × 0.45 ≈ **987** |
| Escape | 31,579 ÷ 6 ≈ **5,263** | 5,263 × 0.45 ≈ **2,368** |

### 5.4 Reading these back into real actions — and a real tension this surfaces

At Idle's 395-credit 5-hour window: **395 Low-reasoning messages**, or ~158 Medium, or ~66 High —
genuinely generous for one real study session, a meaningful improvement in headroom over the old
RunPod-proxy numbers (25 credits) purely because of the cheaper bridge-phase baseline.

**But Deep Research (≈2,579 credits) still doesn't fit inside Idle's entire 5-day budget (877
credits), or even Mach's (2,193 credits)** — only Escape's 5-day budget (5,263 credits) covers it,
and only for about two calls. This is the §2.4 finding playing out concretely: because Deep
Research's cost is driven by Elicit's external pricing (unaffected by which LLM provider Eulen
uses), **cheaper chat inference does not make Deep Research proportionally more affordable** — if
anything, the gap look starker now, because chat got dramatically cheaper while Deep Research
didn't. This is either confirmation that gating Deep Research off Idle and rationing it tightly
even on Mach is correct (consistent with the already-decided entitlement matrix), or a signal that
the ASSUMED $0.49/call Elicit cost or the assumed monthly budgets need real figures before this
particular number is trusted. Both readings point the same direction: **this is exactly the kind
of tension real founder-supplied inputs would resolve, and this document surfaces it rather than
smoothing it over.**

---

## §6. The aggregate/concurrent risk — the half that actually matters more

Full methodology in `doc/USAGE_FORECASTING_METHODOLOGY.md` Part 6 — this section applies it
directly.

### 6.1 Why this is the dominant risk, restated plainly

§4 already showed the *per-user* worst case is fully bounded by construction — no forecasting
uncertainty at all. The real open risk is **how many students are simultaneously active and
near their ceiling at once** — and Eulen's specific usage driver (the academic calendar) is a
textbook *correlating* mechanism: exam periods don't spread risk across independent users the way
a typical SaaS product's usage does, they concentrate it. A small, early user base is exactly the
regime where this kind of correlated risk is least diversified away
(`USAGE_FORECASTING_METHODOLOGY.md` §6.2, citing the "SaaS as an insurance product" framing).

### 6.2 The correct modeling tool: queueing theory, not summed per-user worst cases

This is precisely the shape `AIMWARE_CONCEPT.md` §4.7's queueing-not-hard-failure commitment
already anticipates at the infrastructure layer. The methodology
(`USAGE_FORECASTING_METHODOLOGY.md` §6.3, §7.2):

1. Estimate peak concurrent active users during an exam-period spike, by applying §3's seasonal
   multiplier to a base active-user projection — **this input has to come from the founders'
   actual growth/go-to-market plan, not from research**, since it depends on real business
   decisions (which universities Eulen launches with, how concentrated their exam calendars are).
2. Convert that into an Erlang-style traffic-intensity figure: concurrent sessions × average
   inference time per session, using this document's §1 cost/throughput inputs re-run at peak
   utilization rather than the low-duty-cycle assumption §1 uses for steady-state cost.
3. Size capacity to a deliberate multiple of that peak estimate (the Shopify Black-Friday pattern:
   test to 150%+ of a known baseline; where no baseline exists at all, simulate the modeled peak
   directly and observe where it actually breaks, rather than picking a multiplier by analogy
   alone).
4. Treat the result as an **infrastructure-provisioning budget line**, separate from the per-tier
   COGS ceilings in §5 — "how much capacity must be reservable for exam weeks" is a different
   number from "what's the safe per-user credit allowance."

### 6.3 A bridge-phase-specific wrinkle worth naming

**Inference.** During the bridge phase specifically, Eulen doesn't provision its own GPU capacity
— DeepInfra's shared infrastructure absorbs that. This is a real relief (Eulen isn't on the hook
for over- or under-provisioning its own hardware for an exam-week spike it can't yet size
precisely) but introduces a different risk: **exposure to DeepInfra's own concurrency limits and
uptime during Eulen's peak**, which `doc/INFERENCE_PROVIDER_COMPARISON.md` did not find published
rate-limit numbers for (a real gap, flagged there). Before committing production traffic to the
bridge phase, confirming DeepInfra's actual concurrent-request ceiling — and whether it can be
raised via a support conversation ahead of a known exam-period spike — is a concrete, actionable
follow-up this document surfaces but cannot resolve alone.

### 6.4 Direct answer to which risk matters more

**The aggregate/concurrent case, by a wide margin.** The per-user case carries zero forecasting
uncertainty once credit values are set (§4); the aggregate case is genuinely open, depends on
real business inputs this document doesn't have, and is structurally the kind of risk that doesn't
average out at Eulen's likely launch scale. **Recommendation: weight capacity/concurrency modeling
at least as heavily as further refinement of the per-credit arithmetic in §5** — the arithmetic
answers "is any one user's maximum bill acceptable," which is the less dangerous of the two
questions Eulen actually faces.

---

## §7. Handling the bridge-phase → native-phase transition without a jarring cut

**Inference, not addressed in any of the three source documents individually — this is where
synthesizing them surfaces a genuine, previously-unstated risk.** §0 already established the
bridge-phase (DeepInfra) cost per message is roughly 16× cheaper than the native-phase (self-hosted
RunPod/Qwen) proxy estimate. If Eulen sets generous bridge-phase limits reflecting the cheap
DeepInfra economics, and then migrates to self-hosted Qwen at a materially higher real cost per
message, **a naive migration would require cutting every student's allowance** — precisely the
kind of undisclosed, unpleasant cliff `EULEN_COMPETITIVE_LANDSCAPE.md`'s "Coffee Break" finding
already identifies as this category's worst failure mode, self-inflicted at the exact moment Eulen
would otherwise want to be *celebrating* shipping its own trained model.

**Three options, not resolved here — a real founder decision:**

1. **Set bridge-phase limits conservatively, against native-phase (RunPod) economics from day
   one**, accepting a smaller-than-necessary allowance during the cheap bridge phase, so the
   eventual migration requires no cut (possibly even an increase, which is a much better user
   experience moment than a decrease).
2. **Set bridge-phase limits generously, against real DeepInfra economics, and treat the
   eventual migration as requiring a deliberate, well-communicated adjustment** — accepting the
   PR/trust cost of a change, in exchange for a better free/paid experience during the bridge
   phase itself while it matters most for early adoption and word-of-mouth.
3. **Set bridge-phase limits against DeepInfra economics, but re-benchmark and re-derive native-
   phase numbers the moment real Qwen throughput data exists** (rather than relying on the current
   proxy estimate) — the native-phase cost gap might narrow once real self-hosted throughput is
   measured rather than assumed, which could make option 2's transition much smaller than this
   document's current numbers suggest, or could confirm it's exactly as large as feared.

This document flags the tension and the options; which one to take is exactly the kind of scope-
setting decision that shouldn't be resolved by research alone.

---

## §8. Subscription prices and margin — given fixed prices, not solved for them

**Prices themselves are already `[DECIDED]`** (`AIMWARE_CONCEPT.md` §4.9.1: Idle $0/Mach
$10/Escape $30) — this section is not proposing different prices, it's showing what margin the §5
credit allocations imply against those fixed prices, given the ASSUMED targets.

| Tier | Price | Assumed COGS ceiling | Implied gross margin |
|---|---|---|---|
| Idle | $0 | $1.00 (a real cost, not revenue-offset — free tier is a customer-acquisition spend) | N/A — Idle is a cost center by design |
| Mach | $10 | $2.50 | 75% (by construction — this was the input, not a finding) |
| Escape | $30 | $6.00 | 80% (by construction — same) |

**The honest thing to say here:** because the margin targets were themselves ASSUMED inputs (§5.1),
this table doesn't independently validate anything — it's circular by design, the same way
`USAGE_LIMIT_RESEARCH.md`'s original version was. **The real question this section can't answer
without founder input is whether 75%/80% are the right targets** for a self-hosted-eventually,
managed-provider-initially AI product at Eulen's stage — that's a business judgment call, not a
research finding.

---

## §9. Safety margin

> **Superseded for the numeric percentage — see §11.** The reasoning below for
> *why* a safety margin belongs in the model is unchanged and still the
> justification; the founders have since set the actual percentage (35%, §11).

**Inference, synthesizing considerations raised across all three source documents but not
previously assembled into one place.** A responsible credit allowance should not be computed
directly against the raw §1–§2 cost figures — it should include headroom for:

- **Provider price changes.** `doc/INFERENCE_PROVIDER_COMPARISON.md` §4.3 notes DeepSeek's own
  pricing changed twice in the two weeks before that report was written, and flags peak/off-peak
  billing pass-through as unconfirmed for any reseller. Bridge-phase costs should be treated as
  **more volatile**, not less, than the eventual self-hosted-native economics.
- **Retries.** A failed generation that gets retried consumes real tokens twice; §1–§2's costs
  assume one clean pass per action.
- **Caching differences.** DeepInfra and other resellers' pricing tables (§2.3 of
  `INFERENCE_PROVIDER_COMPARISON.md`) include separate, lower cached-input rates this document
  did not build into its baseline calculation (§1.3 uses the non-cached input rate throughout) —
  real caching behavior could make actual costs lower than this document's estimate, which is a
  conservative-direction gap, not a risk-increasing one.
- **Other operational costs not modeled here** — the web-search and attachment-processing APIs
  (§2.2) are the only non-chat costs priced in this document; Eulen's broader infrastructure
  (Supabase, Tinybird, hosting, the memory layer's own LLM-mediated write path from
  `EULEN_MEMORY_ARCHITECTURE.md`) all draw real cost this document does not attempt to allocate
  into a per-credit figure.

**Recommendation, consistent with the structural-engineering precedent
`USAGE_FORECASTING_METHODOLOGY.md` §4.1 found (2–2.5× "factor of safety" for common applications,
4× for critical components):** apply a **padding percentage to the cost-per-credit figure before
dividing into the budget**, not to the final credit count — i.e., compute allowances against
`cost_per_credit × (1 + safety_margin)` rather than the raw §1.3 figure. The exact percentage is
a judgment call the founders should set explicitly (a 20–50% pad is a defensible starting range
given the volatility flagged above, itself not a sourced number, stated as this document's own
reasoned suggestion, not a research finding).

---

## §10. What the founders need to supply before any of this is real

Every one of the following remains a labeled placeholder:

- Real target free-tier COGS ceiling and real target paid-tier gross margins (currently ASSUMED
  $1.00 flat / 75% / 80%, §5.1, §8).
- Real average token volume per Low/Medium/High-reasoning message (currently ASSUMED 1,500 /
  3,750 / 9,000 total tokens, §1.2, §2.2).
- Real expected Deep Research and Council call volume per active user (currently ASSUMED, §2.2) —
  this one matters more than it might look, given §5.4's finding that Deep Research's affordability
  is highly sensitive to this input.
- A base active-user growth projection for the peak-concurrency calculation (§6.2, point 1) — a
  business projection, not something research can supply.
- A decision on the bridge-phase-to-native-phase transition strategy (§7) — three options
  presented, none chosen.
- A chosen safety-margin percentage (§9).
- Whether a beta/pilot cohort is planned before general availability
  (`USAGE_FORECASTING_METHODOLOGY.md` §2.4) — the only method identified anywhere in this research
  program capable of producing real Eulen-specific usage data before full launch.

None of these are guessed at above. Where a number appears in this document without one of these
inputs, it is because it was computed transparently from a real, cited source (DeepInfra's actual
pricing, the actual algorithm/methodology recommendations) — never invented to fill a gap.

---

## §11. Final decision record — closing Open Risk #4

**This section is the authoritative closure of `AIMWARE_CONCEPT.md` Open Risk #4.** Everything
above (§1–§10) was built by hand, one calculation at a time, and flagged every number it could not
finalize. This section records what the founders actually decided once two further things existed
that §1–§10 didn't have: (1) an executable, tested simulation package that could measure the
*consequences* of a candidate set of inputs instead of only computing them once by hand, and (2)
real external comparable-product benchmarks, researched specifically because the founders correctly
pushed back on leaving this model "provisional" indefinitely for lack of Eulen's own traffic data —
real usage data doesn't exist pre-launch, but real *comparable* usage data does, and research should
find it before treating the model as unfinishable.

### 11.1 The executable model

`eulen-backend/economics/` (Python, Pydantic-validated, 30/30 tests passing) is now the source of
truth for any future recalibration of these numbers — not this document's §1–§9 hand arithmetic,
which remains correct as a *method* explanation but is no longer where the live numbers live. Every
economically meaningful parameter (provider, model, pricing, action costs, bucket-split fractions,
tier entitlements, safety margin, overage markup) is a field on one swappable, immutable
`EulenEconomicConfig` object; provider switching between DeepInfra (active default) and RunPod (the
long-term, `[DECIDED]` self-hosted destination, `AIMWARE_CONCEPT.md` §4.2/§4.3) is `.with_provider(...)`
— a config change, not an architectural one, exactly as the founder required. Running
`python economics/run.py` regenerates `economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` from current
inputs; that generated report, not this document, is the number to check first after any future input
change.

### 11.2 Decisions made this round

- **Safety margin: 35% padding on cost-per-credit** (§9's 20–50% range, founder-selected midpoint).
- **Overage markup: 1.4×** — a modest markup, not sold at cost, within the founder-approved 1.3–1.5×
  range. Simulated effect: closes most of the Deep-Research-on-Mach heavy-usage margin gap (naive
  57–61% true margin without it, ~75–77% with it) without being a punitive rate.
- **Bridge-to-native migration strategy: option 2 of §7's three** — size bridge-phase (DeepInfra)
  limits generously against real DeepInfra economics now, and treat the eventual migration to
  self-hosted Qwen/RunPod as a deliberate, well-communicated adjustment later, rather than
  under-sizing today against a still-unmeasured native-phase proxy.
- **Council stays Escape-exclusive** (already the working assumption; now economically confirmed,
  not just asserted) — simulated margin impact is negligible (within ±0.1 percentage points) on both
  Mach and Escape, meaning this is a pure product/positioning decision, not a cost-driven one.
- **Deep Research's "limited on Mach / full on Escape" split is economically necessary, not just a
  tier-differentiation convention** — simulated under heavy usage, unrestricted Deep Research access
  on Mach costs roughly 21 percentage points of gross margin (75.3% with the feature vs. 96.6%
  without it), which would push Mach materially below its 75% target. This validates the entitlement
  matrix's existing "Limited" framing (`AIMWARE_CONCEPT.md` §4.9.2) with a real number behind it for
  the first time.
- **The 5-day:5-hour bucket ratio is widened from 2.222× to 3.25×** (§11.3) — the single substantive
  numeric change this round made, in direct response to the founder's explicit instruction to
  evaluate sufficiency against real benchmarks before locking anything in.

### 11.3 The sufficiency evaluation the founder asked for

The founder's directive was explicit: don't declare these numbers final or provisional by default —
determine whether the simulated Mach allowance (originally 731 credits/5h, 1,624 credits/5d) is
actually *sufficient* for real student usage, using real external comparable-product benchmarks
where Eulen has none of its own. `doc/COMPARABLE_USAGE_BENCHMARKS.md` did that research (WildChat and
LMSYS-Chat-1M's real conversation-log datasets, LearnLM/Chrysalis tutoring-specific studies, a Harvard
AI-tutoring session-duration pre-print, and — the single most load-bearing comparable found —
OpenAI's own real, telemetry-tuned ChatGPT Plus rolling-window rate limit). Its four-scenario
verdict, applied here:

| Scenario | Real-benchmark estimate | Against the (pre-widening) 731-credit/5h Mach window | Verdict |
|---|---|---|---|
| Normal daily session | 15–35 messages (Harvard 45–70 min session × plausible exchange cadence) | ~15–88 credits (Low–Medium) | Trivially sufficient |
| Moderate-to-heavy session | 60–120 messages | ~60–300 credits (Low–Medium) | Comfortably sufficient |
| Exam-night cram (single 5h window) | 100–250 messages (independently cross-checked against OpenAI's own rate-scaled 5-hour equivalent, ~250–270) | 100–250 credits at Low; ~1,500 credits at High | **Sufficient at Low/Medium; binds under sustained High-reasoning use** |
| Several consecutive heavy days (5-day window) | 4–5 heavy nights × 100–250 msgs/night = 400–1,250 credits | Against the *original* 1,624-credit 5-day bucket: 62–77% consumed at the upper end | **The one genuine soft spot — not the 5-hour window, the 5-day:5-hour ratio** |

**Two structural findings from the same research pass, both directly load-bearing for this
document's own §1.2 and §5.3:**

1. **Token-per-message assumptions were, if anything, generous, not thin.** Real general-chat data
   (WildChat, LMSYS-Chat-1M) brackets an ordinary exchange at ~280–740 total tokens; every real
   assistant-response figure found across this entire research pass came in at or below Eulen's
   700-output-token ASSUMED baseline. **No change made to §1.2/§2.2's token assumptions** — they were
   tested against real data and held up.
2. **The 5-hour window was found generously, not thinly, sized** — Mach's 731-credit allowance sits
   at roughly 2.7–4.5× a directly comparable real competitor's own telemetry-tuned rate limit
   (OpenAI ChatGPT Plus, rate-scaled to a 5-hour window), for a nominally pricier tier ($20/mo Plus
   vs. $10/mo Mach). **No change made to the 5-hour bucket** — shrinking it would have removed real
   headroom the research confirmed is being used productively (a High-reasoning-heavy single-window
   cram session is the one place the 5-hour number is *already* the binding constraint, not slack to
   cut).

**The actual fix, applied in `economics/eulen_economics/providers.py`'s `default_tiers()`:** rather
than growing or shrinking the 5-hour bucket, the 5-day bucket was grown relative to it — the
`bucket_5d_fraction_of_monthly` / `bucket_5h_fraction_of_5d` split was re-solved so the 5-day:5-hour
ratio widens from 2.222× to **3.25×** (the midpoint of the benchmark document's own recommended
3.0–3.5× range) while leaving the 5-hour bucket numerically identical to before. Re-run against the
same upper-range multi-day scenario: 1,250 credits against the new 2,376-credit Mach 5-day bucket is
**52.6% consumed, not 77%** — a materially healthier margin for a second exam clustered in the same
rolling window, non-cram usage earlier in the week, or any Medium/High-reasoning mix, without
disturbing the number the research validated as already correctly sized.

### 11.4 Final numbers

Generated by `economics/run.py` against DeepInfra bridge-phase pricing, 35% safety margin, 1.4×
overage markup, and the widened 3.25× bucket-ratio — full report at
`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md`:

| Tier | 5-hour bucket (credits) | 5-day bucket (credits) | Cost/credit (safety-margin-inclusive) |
|---|---|---|---|
| Idle | 292 | 950 | $0.000257 |
| Mach | 731 | 2,376 | $0.000257 |
| Escape | 1,754 | 5,702 | $0.000257 |

Simulated margins hold at healthy levels across expected, heavy, and exam-period-peak usage
profiles after this change (true margin, including overage revenue): Mach 75.6–90.2%, Escape
88.4–95.9%, depending on profile — see the regenerated report's §4 for the full breakdown by
profile and the naive-vs-true margin distinction §0's bug-fix made visible.

### 11.5 What is still genuinely open after this round

Consistent with §10's own discipline — nothing below is guessed at to make this section feel more
finished than it is:

- **Real Eulen-specific traffic remains unmeasured.** The recalibration trigger from §3/`USAGE_LIMIT_RESEARCH.md`
  §4.2 is unchanged: the first 30 days of production traffic, or the first 1,000 active users,
  whichever comes first, should re-run this model against real data, not comparable-product proxies.
- **The aggregate/concurrent capacity risk (§6) is untouched by this round** and remains the larger of
  the two risks per §6.4's own finding — it needs a real founder-supplied growth/go-to-market
  projection and confirmation of DeepInfra's actual concurrency ceiling, neither of which any amount
  of further research or simulation can supply on its own.
- **The RunPod native-phase throughput figure is still a proxy** (a 32B-class-model benchmark, not
  Eulen's actual fine-tuned Qwen3.8-Max-27B checkpoint) — §7's option 3 (re-derive native-phase
  numbers once real throughput data exists) was not chosen over option 2, but remains available to
  revisit once that data exists.
- **The institutional volume-discount numeric schedule** (`AIMWARE_CONCEPT.md` §4.9.3, referenced
  from Open Risk #9) was explicitly out of scope for this round and stays open on its own.
