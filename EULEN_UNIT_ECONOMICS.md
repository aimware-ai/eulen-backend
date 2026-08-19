# Eulen — Unit Economics Model

**Status: `AIMWARE_CONCEPT.md` Open Risk #4 is CLOSED (§11), Open Risk #9's remaining
institutional-discount item is CLOSED (§12.4), and the RunPod/Qwen self-hosting plan this document
originally priced against has been REMOVED (§13, founder decision).** §1–§10 below are this model's
original build-out, kept intact for the method and reasoning they document, but their specific
numbers have been superseded by an executable simulation package (`economics/`) and real external
benchmark research. §11 records the usage-limit decision round; §12 records a second round covering
the Jordan growth/concurrency model and the institutional discount schedule; §13 records the
RunPod/Qwen removal and corrects the guidance in §7 and §12.4 that depended on it. Built step by
step from three research passes: `doc/USAGE_LIMIT_RESEARCH.md` (enforcement algorithm + first cost
model), `doc/INFERENCE_PROVIDER_COMPARISON.md` (real bridge-phase provider pricing), and
`doc/USAGE_FORECASTING_METHODOLOGY.md` (usage-distribution and worst-case methodology), then
finalized against `doc/COMPARABLE_USAGE_BENCHMARKS.md` (real comparable-product usage benchmarks)
and the founder's own explicit decisions across three rounds.

**Read this first if you only read one thing:** §11, §12, and §13. Everything before them is the
derivation this document originally used to get there — including the DeepInfra-vs-RunPod cost
comparison in §0/§1.4/§3 that §13's removal decision was itself built on, which is why that history
is preserved rather than deleted. The numbers stopped at §11/§12, but the reasoning in §1–§9 does
not need to be re-read to trust §11/§12/§13's conclusions — it's cited from there, not
repeated.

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

> **MOOT — see §13.** The founder removed the RunPod/Qwen self-hosting plan this whole section is
> about transitioning *to*. There is no longer a native phase to migrate toward, so none of the
> three options below is being chosen, and the "jarring cut" risk this section identifies no longer
> applies (there is nothing to transition into that would trigger it). Preserved as the historical
> record of a real risk that correctly informed the eventual decision in §13, not as a live open
> question.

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

### 11.5 What was still genuinely open after this round — see §12 for what happened to each

Consistent with §10's own discipline — nothing below was guessed at to make this section feel more
finished than it was at the time:

- **Real Eulen-specific traffic remains unmeasured.** The recalibration trigger from §3/`USAGE_LIMIT_RESEARCH.md`
  §4.2 is unchanged: the first 30 days of production traffic, or the first 1,000 active users,
  whichever comes first, should re-run this model against real data, not comparable-product proxies.
  **Founder direction, §12.1: this stays deferred by design, not a blocker.**
- **The aggregate/concurrent capacity risk (§6) is untouched by this round** and remains the larger of
  the two risks per §6.4's own finding — it needs a real founder-supplied growth/go-to-market
  projection and confirmation of DeepInfra's actual concurrency ceiling, neither of which any amount
  of further research or simulation can supply on its own. **Addressed in §12.2** with a real
  population anchor and three named adoption scenarios.
- **The RunPod native-phase throughput figure is still a proxy** (a 32B-class-model benchmark, not
  Eulen's actual fine-tuned Qwen3.8-Max-27B checkpoint) — §7's option 3 (re-derive native-phase
  numbers once real throughput data exists) was not chosen over option 2, but remains available to
  revisit once that data exists. **Founder direction, §12.3: stays deferred — capacity/cost accounted
  for using the existing proxy, no new throughput benchmarking done.**
- **The institutional volume-discount numeric schedule** (`AIMWARE_CONCEPT.md` §4.9.3, referenced
  from Open Risk #9) was explicitly out of scope for this round and stays open on its own.
  **Closed in §12.4.**

---

## §12. Second decision round — growth modeling and institutional pricing

The founder gave explicit direction on each of §11.5's four remaining items, rather than leaving
them all in a single undifferentiated "still open" bucket. This section records what happened to
each one, in the same order.

### 12.1 Real Eulen-specific traffic — stays deferred, by design, not a gap

**Founder direction:** real usage data must remain deferred until Eulen is live and generating it —
and its absence should **not** be treated as a reason to block or hedge any current pricing/financial
decision. Reasonable external benchmarks and modeled assumptions are the standing basis for every
number in this document until real data exists.

**Nothing changes as a result of this** — it is a confirmation of the posture §3, §11.3, and
`doc/COMPARABLE_USAGE_BENCHMARKS.md` already took, made explicit rather than left implicit. The
recalibration trigger (first 30 days of production, or first 1,000 active users) is unchanged and
remains the point at which real data *should* start informing this model — not a precondition for
treating the model as usable before then.

### 12.2 Aggregate/concurrent capacity — a real Jordan growth model

**Founder direction:** don't leave this to me. Propose a practical growth model using real Jordan
population/enrollment data and realistic adoption scenarios, clearly labeling every assumption. The
founder's own stated ambition: Eulen should reach, at minimum, **awareness across all university
students in Jordan** — with no reliable numeric projection beyond that.

**Addressable population (Observed, cited).** Jordan's Ministry of Higher Education and Scientific
Research, via Petra (the Kingdom's official government news agency), reported on 2026-05-14, for
academic year 2025-2026: **480,009 total students enrolled in Jordan's higher-education sector** —
287,320 (60%) in public institutions (10 universities, 10 university colleges), 192,689 (40%) in
private institutions (18 universities, 42 community colleges). Of the total, **55,410 (11.5%) are
international students from 119 countries**, leaving **424,599 Jordanian nationals**. This is now
`eulen-backend/economics/eulen_economics/growth.py`'s `JORDAN_TOTAL_TERTIARY_ENROLLMENT` constant —
the addressable-market anchor this document's earlier §6.2 said only the founders could supply.

**Three adoption scenarios, each an ASSUMED milestone shape anchored to a real external benchmark —
none of these percentages are sourced numbers themselves, each is this document's own reasoned
interpolation, explicitly labeled as such:**

- **Conservative anchor:** standard early-stage consumer/SaaS market-sizing guidance — startups
  typically capture 1–5% of their serviceable addressable market in the first few years, with a
  realistic 3-year benchmark closer to ~2% (statsforstartups.com / shno.co market-sizing guidance).
- **Base anchor:** Khanmigo's own real, sourced engagement floor — only ~15% of students *with
  product access* use it regularly (`doc/COMPARABLE_USAGE_BENCHMARKS.md` §2.1, Khan Academy's own
  redesign announcement). Eulen's direct-to-student distribution (no K-12-style institutional
  gatekeeping standing between the product and the student) plausibly clears this floor at maturity
  under a realistic, non-aggressive scenario.
- **Optimistic anchor, bounded two ways:** on the upper side, a global 20,000-respondent study finds
  over 70% of students already use ChatGPT specifically (74% in developed countries), and a UK survey
  found generative-AI usage for assessments jump from 53% to 88% in a single year (HEPI/Kortext 2025
  Student Generative AI Survey) — evidence the underlying *behavior* is already normalized at a
  70–90% ceiling, but evidence about the category, not about any one branded product's achievable
  share, since ChatGPT's free tier and universal brand awareness are not transferable advantages.
  Optimistic is deliberately kept well under this ceiling. On the lower side, a real single-product
  outlier disciplines how aggressive "optimistic" is allowed to be: Fizz, a campus social app, reached
  70–95% download penetration at specific US campuses within roughly a year (TechCrunch, 2022–2023
  reporting) — aided by direct incentives (free food for downloads) and social-network viral loops.
  Eulen's own Study Groups / shared-thread feature (`EULEN_UX_BLUEPRINT.md` §7.7) is a structurally
  similar viral mechanism for a study tool, which is why Optimistic is allowed to run meaningfully
  above the generic SaaS benchmark — but Fizz's own numbers are a single-campus, incentivized
  outlier, not a national-market organic-adoption precedent, so Optimistic deliberately stays well
  under Fizz's own figures too.

| Scenario | Year 1 | Year 2 | Year 3 | Mature (Year 4+) |
|---|---|---|---|---|
| Conservative | 1.0% (4,800 users) | 3.0% (14,400) | 6.0% (28,801) | 10.0% (48,001) |
| Base | 3.0% (14,400) | 10.0% (48,001) | 18.0% (86,402) | 25.0% (120,002) |
| Optimistic | 8.0% (38,401) | 20.0% (96,002) | 35.0% (168,003) | 50.0% (240,004) |

**The founder's stated floor — "awareness across all university students in Jordan" — is
*awareness*, not active usage**, and is treated here as a separate, easier-to-clear funnel stage: a
population of 424,599–480,009 spread across a bounded, enumerable set of 28 universities and 52
university colleges is a tractable grassroots/campus-ambassador marketing target, structurally
unlike trying to reach "awareness" across an unbounded global market. Nothing in this section
depends on resolving exactly how full awareness is achieved (a go-to-market question, not an
economics one) — only the *active-usage* fraction of it matters for the capacity math below.

**Concurrency and RunPod infrastructure sizing at each milestone** (§13 note: the RunPod columns
below are now a hypothetical capacity comparison, not a planning figure — the founder removed the
RunPod/Qwen self-hosting plan after this section was written; the concurrency/peak-session figures
remain live and provider-independent), computed by feeding each
scenario's active-user count through the same `aggregate.py` estimator already used for the
single-cohort illustration in Sec 8 of the generated report, holding `fraction_active_in_peak_window
= 0.15` and the seasonal exam-period multiplier `2.35×` (already Observed/cited from the
Quizlet/Google Trends study, §3 above) constant across all milestones. RunPod pod counts and monthly
infra cost reuse `providers.py`'s existing, already-flagged 32B-class-model throughput proxy
(577 tokens/sec peak, 3.0× duty-cycle discount → ~192 effective tokens/sec/pod) — **deliberately no
new throughput benchmarking was done for this**, per the founder's explicit instruction (§12.3).
Full table: `economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` §9. Selected milestones:

| Scenario | Milestone | Active users | Peak concurrent sessions | RunPod pods needed | RunPod monthly infra cost |
|---|---|---|---|---|---|
| Conservative | Year 1 | 4,800 | 1,692 | 66 | ~$67,016 |
| Base | Year 1 | 14,400 | 5,076 | 198 | ~$201,048 |
| Base | Mature | 120,002 | 42,301 | 1,650 | ~$1,675,402 |
| Optimistic | Mature | 240,004 | 84,601 | 3,300 | ~$3,350,804 |

**Reading this honestly:** these RunPod pod counts and dollar figures are a **capacity-accounting
exercise, not a validated infrastructure budget** — they inherit every caveat the underlying proxy
already carries (a 32B-class-model benchmark, not Eulen's actual fine-tuned checkpoint; an ASSUMED
3×–5× duty-cycle discount). Their value is directional and comparative: they show infra needs scale
roughly linearly with the adoption scenario (as expected, since concurrency is a linear function of
active users at fixed behavioral assumptions), and they give a first-order sense of scale (tens of
pods at a modest Year-1 cohort, low thousands at Optimistic maturity) worth having on record before
launch, not a number to commit capital against without the real throughput work §12.3 explicitly
defers. **DeepInfra's own concurrency ceiling remains an unconfirmed gap** (`doc/INFERENCE_PROVIDER_COMPARISON.md`)
— during the bridge phase specifically (where Eulen actually operates today), this RunPod-pod
accounting is not the immediate capacity question; DeepInfra's shared infrastructure is. That gap is
unchanged by this section and remains genuinely open (§6.3).

### 12.3 RunPod native-phase throughput — deliberately still deferred (later superseded, §13)

**Founder direction at the time:** keep RunPod's expected capacity, infrastructure requirements, and
costs accounted for in the overall economics, but defer the detailed, tedious throughput/
implementation work — not tonight's priority. **§13 note:** the founder's subsequent decision to
remove the RunPod/Qwen plan entirely means this deferred work is no longer owed at all, not merely
postponed — nothing below is a live to-do.

**Honored exactly as stated.** §12.2 above folds RunPod capacity and cost into the growth model using
the *existing* proxy figures already in `providers.py` (`RUNPOD_A100_SELF_HOSTED`) — no new
benchmarking, no new throughput measurement, no change to `runpod_economics`'s underlying numbers.
This satisfies "keep it accounted for" without doing the "detailed and tedious" work the founder
explicitly named as out of scope for this round. §7's option 3 (re-derive native-phase numbers once
real throughput data exists) remains available whenever that work becomes the priority.

### 12.4 Institutional volume-discount schedule — closes the remainder of Open Risk #9

**Founder direction:** the discount structure should follow from Mach/Escape's own already-decided
pricing and this package's own completed margin math — not from new external research. Determine
what's financially defensible without undermining Mach/Escape's economics.

**Method.** `eulen_economics/institutional.py` sweeps only `monthly_price_usd` downward by a discount
fraction, holding every other tier parameter (bucket sizes, action costs, entitlements) identical to
retail, and re-runs the exact same population simulation used everywhere else in this package —
under the **heavy** usage profile specifically, not expected usage, because institutional/
university-affiliated cohorts are plausibly correlated toward heavier, more exam-synchronized usage
than the general individual population (the same correlated-demand concern §6 already raises for
the aggregate case). A margin floor of **50% true margin** was chosen as the bar a discount level
must clear to count as "defensible" — BEST-JUDGMENT, not externally sourced: comfortably above raw
COGS breakeven, with real headroom for the uncosted operational overhead §9 already names (Supabase/
Tinybird/hosting, the memory layer's own LLM-mediated write path), against a retail heavy-usage
baseline of 76.4% (Mach) / 89.1% (Escape).

**The finding, stated plainly because it's the honest one, not the expected one: cost is not the
binding constraint on institutional discounting at current DeepInfra bridge-phase economics.** The
sweep (`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` §10) shows Mach clearing the 50% floor up to
a **90% discount** (margin 50.2% at $1.00/seat/mo) and Escape clearing it at every discount tested up
to 90% (margin 59.7%). This is a direct consequence of §0's own headline finding — DeepInfra bridge
pricing is roughly 16× cheaper per message than the RunPod proxy — carried through to its logical
conclusion: **the current cost structure gives far more discount headroom than any realistic
institutional deal would ever use.**

**This means the actual discount ceiling should be set by market/positioning judgment, not cost** —
offering anywhere near a 90% discount would badly undervalue and commoditize the product regardless
of whether the unit economics technically allow it. **Recommended schedule (BEST-JUDGMENT, using
standard enterprise/education-SaaS volume-discount conventions, not derived from further external
research per the founder's own direction)**, all of it far inside the cost-driven ceiling and
therefore carrying negligible incremental margin risk relative to retail:

| Seats | Discount | Mach true margin at this discount | Escape true margin at this discount |
|---|---|---|---|
| 10–49 | 10% | 74.9% | 88.1% |
| 50–199 | 20% | 73.3% | 87.0% |
| 200–499 | 30% | 71.4% | 85.6% |
| 500+ (flagship/anchor deals, negotiable) | up to 35–40% | ~68–69% | ~83–84% |

Every tier in this schedule sits within a few points of the retail heavy-usage margin — meaningfully
different from the retail price, not meaningfully different from the retail *risk*. This is a
genuine business decision, not a resolved research finding, and is presented as this document's own
recommendation rather than something the math alone proves correct — but the math does establish,
concretely, that the schedule is not COGS-constrained.

**Update, §13: the caveat this schedule originally carried here no longer applies.** This
paragraph originally warned that the discount ceiling was a bridge-phase-specific finding that
would need re-validating if Eulen ever migrated to native RunPod hosting mid-contract (a real risk
given `AIMWARE_CONCEPT.md` §4.9.3's 12-month institutional lock-in). §13 records that the RunPod/Qwen
self-hosting plan has since been **removed** — there is no planned migration to a materially more
expensive architecture for this schedule to be caught out by. The schedule should still be
re-checked if the underlying provider or model is ever changed for ordinary vendor reasons (the same
diligence any cost-derived pricing decision warrants), but that is a materially smaller, unscheduled
risk than the specific RunPod-migration scenario this paragraph used to warn about.

---

## §13. Third decision round — the RunPod/Qwen self-hosting plan is removed

**Founder decision, made directly on the strength of this document's own findings.** The founder
reviewed the calculations, financial analysis, and figures established across every round of this
report (§0's ~16× cost multiplier finding above all) and decided: **Eulen will not train and will
not run a Qwen model on RunPod.** This section is the authoritative record of that reversal and of
every downstream correction it required — read it alongside `AIMWARE_CONCEPT.md` §4.2.1 (the
primary-source record of the same decision) and `AIMWARE_CONCEPT.md` §4.3 (the book library's
redefined role).

### 13.1 What was removed, and why

`AIMWARE_CONCEPT.md` previously committed, as `[DECIDED]`, to a specific long-term architecture:
Eulen would be a **fine-tuned Qwen3.8-Max-27B checkpoint, self-hosted on RunPod**, with DeepInfra
serving an off-the-shelf model only as a temporary **bridge phase** until that fine-tune was trained
and validated. This document's own §0 and §1 built the evidence that ultimately undid that plan: a
Low-reasoning message costs **roughly 16× more** on the RunPod self-hosted proxy than on DeepInfra
serving an existing model, and §12.4 additionally found the DeepInfra-priced cost structure gives
Eulen far more institutional-discount headroom than any realistic deal would use — two independent
findings both pointing the same direction, that the "bridge phase" was doing more economic work on
its own merits than the destination it was supposedly bridging toward. The founder's own words,
verbatim: *"dispatch an agent to remove the previously planned decision to train and/or run a Qwen
model on RunPod, based on the calculations, equations, financial analysis, and figures established
throughout the report rounds."*

### 13.2 What replaces it

**Eulen runs on a managed third-party inference provider serving an existing model — not a
self-hosted, Aimware-trained fine-tune.** The currently active pairing (DeepInfra serving
DeepSeek-V4-Flash-0731) is no longer described as a "bridge phase" pending a later migration; with
the migration destination removed, it is Eulen's standing inference architecture. `AIMWARE_CONCEPT.md`
§4.2.1 deliberately does **not** hardcode this specific pairing as a new fixed, `[DECIDED]`
architectural commitment the way Qwen once was — that pairing is exactly the kind of operational
detail this economics repository is built to keep current, and re-litigating it here would risk
repeating the same mistake in a new form. The `economics/` package's provider-switching mechanism
(`.with_provider(...)`, `ProviderName.RUNPOD` included) is **kept, not removed** — it is general
configurable-infrastructure flexibility, not an assertion of a migration plan, and remains available
if the provider or model is ever reevaluated for ordinary vendor reasons.

### 13.3 The book library — redefined, not removed

**Explicit founder instruction, not an inference this document drew on its own:** *"This decision
must not affect the book library. Its role is simply redefined: instead of being used for model
training, it will serve as a retrieval library and knowledge source for the model, similar in
purpose to Elicit and retrieval-based paper sources."* The book library's acquisition pipeline
(physical textbook acquisition → in-house scanning → OCR → cleaning → chunking/filtering) is
**unaffected** — every step still happens. Only its final destination changes: the corpus now feeds
Eulen's retrieval/knowledge layer directly (`AIMWARE_CONCEPT.md` §4.3, §4.4.4) rather than a
training-dataset conversion step. Full detail lives in `AIMWARE_CONCEPT.md`, not duplicated here,
since this is a product/architecture decision, not an economics one — this document's role is
recording why the economics justified the reversal, not redesigning the retrieval pipeline.

### 13.4 Every place this document's own guidance needed correcting

Consistent with this document's own citation discipline — nothing below is silently left stale:

- **§7** (the three bridge-to-native transition options) is now moot in its entirety — annotated in
  place rather than deleted, since it's the correct historical record of a real risk that informed
  §13.1's decision.
- **§12.2's** RunPod pod-count/infrastructure-cost table is now a **hypothetical capacity comparison
  only** — annotated in place. The concurrency/peak-session figures in the same table remain live and
  provider-independent (they don't depend on which provider serves the load, only on how much load
  there is).
- **§12.3's** "deliberately deferred" RunPod throughput work is no longer deferred-but-owed — it is
  not owed at all, since there is no RunPod deployment for that work to serve.
- **§12.4's** institutional-discount schedule caveat (re-validate before a RunPod migration) is
  corrected in place: that specific trigger no longer exists. The schedule itself (§12.4's table) is
  **unaffected** — it was never RunPod-priced, only its caveat referenced a since-removed migration
  risk.
- **§0/§1/§3's** DeepInfra-vs-RunPod cost comparison is **preserved, not corrected** — it is the
  evidence base §13.1 cites, and remains accurate as a historical comparison regardless of which
  option the founder chose based on it.

### 13.5 What this does not resolve

This section removes a plan; it does not choose a new one to replace it beyond what was already
established (DeepInfra/DeepSeek-V4-Flash-0731 as the standing, not bridge, arrangement). Two things
explicitly remain open, not decided here or anywhere else in this round:

- Whether a specific provider/model pairing should ever be elevated to a new fixed `[DECIDED]`
  architectural commitment in `AIMWARE_CONCEPT.md`, the way Qwen once was — or whether keeping it
  as a live, economics-repository-tracked detail (as it is now) is the permanent posture.
  `AIMWARE_CONCEPT.md` §4.2.1 flags this explicitly as `[OPEN]`.
- Whether the 128K–200K context-window ceiling (`AIMWARE_CONCEPT.md` §4.2.3), originally calibrated
  against Qwen/RunPod's assumed capability, is still the right number for whichever model actually
  serves Eulen — not re-derived here, flagged `[OPEN]` at the source.
