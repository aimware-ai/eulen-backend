# Eulen — Unit Economics Model

**Status:** ⚠ **Superseded twice** — by measurement on 2026-09-22 and by the fixed-dollar credit
on 2026-09-27 (see the banners below). Retained as the record of the method and of the assumed
inputs it was built on; the canonical figures now live in `config/base.py`,
`eulen/accounts/pricing/catalog.toml` and `EULEN_BACKEND_ARCHITECTURE.md` §18. Eulen runs on a **managed third-party
inference provider serving an existing model** — currently DeepInfra serving
DeepSeek-V4-Flash-0731 — with no self-hosted deployment and no training of any kind
(`AIMWARE_CONCEPT.md` §4.2.1). §1–§9 carry the cost method and the reasoning behind every
input; §10 carries the credit values and the decisions behind them; §11 carries the Jordan
growth/concurrency model and the institutional volume-discount schedule. Built from three
research passes — `doc/USAGE_LIMIT_RESEARCH.md` (enforcement algorithm + first cost model),
`doc/INFERENCE_PROVIDER_COMPARISON.md` (real provider pricing), and
`doc/USAGE_FORECASTING_METHODOLOGY.md` (usage-distribution and worst-case methodology) — and
calibrated against `doc/COMPARABLE_USAGE_BENCHMARKS.md` (real comparable-product usage
benchmarks).

**Where the live numbers are:** `economics/` is the executable model and
`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` is its generated report. This document is the
reasoning; that report is the number to check first after any input change.

---

## §0. The headline finding

Serving Eulen's chat inference through a **managed, multi-tenant provider** costs roughly
**16× less per message** than amortizing a **dedicated, self-hosted GPU pod** over a realistic
duty cycle at Eulen's scale. Priced concretely: **$0.00019/message** on DeepInfra's published
per-token rate for DeepSeek-V4-Flash-0731 (§1.3), against **$0.003/message** on the
self-hosted RunPod A100 proxy model (`USAGE_LIMIT_RESEARCH.md` §4.3, Step 1).

This is a genuine economic finding with a real mechanism behind it — §1.4 explains it — and it
is the basis on which Eulen serves through a managed provider rather than self-hosting
(`AIMWARE_CONCEPT.md` §4.2.1). It also propagates: §5's allowances, §7's margins, and §11.3's
institutional-discount headroom all inherit it, and every one of them would need re-deriving
against a materially different cost basis.

---

> ## ⚠ Superseded by the fixed-dollar credit, 2026-09-27
>
> **A credit is no longer a message.** One credit is **$0.001 of cost**, and every action is
> charged exactly what its calls and vendor units cost at the catalogued price of the model
> that served it (`EULEN_BACKEND_ARCHITECTURE.md` §18.3, §32.75). The per-action weights of §2,
> the peg of §1, the safety margin of §8 and the `w_aux` coefficient are gone — not re-derived,
> removed — because nothing is estimated at charge time any more. **[DECIDED — founder,
> 2026-09-27]**
>
> | | Peg era (2026-09-22) | Fixed-dollar credit (2026-09-27) |
> |---|---|---|
> | One credit | one Low message, $0.00088 margin-inclusive | **$0.001 of cost, exactly** |
> | Idle 5h / 5d | 166 / 541 | **123 / 400** |
> | Mach 5h / 5d | 416 / 1,353 | **203 / 660** |
> | Escape 5h / 5d | 999 / 3,248 | **627 / 2,040** |
> | Web search 5h / 5d | 18/61, 47/152, 112/366 | **13/45, 34/112, 83/270** |
> | A paid tier's worst month | an estimate over a turn distribution | **exact: $4.99 of Mach's $10, $14.95 of Escape's $30** |
> | Deep Research | ≈663 credits, a seat-amortised weight | its exact calls, metered step by step; Mach one run per 5 days |
> | A model-price change | re-denominated every balance | moves what an action costs; students absorb it |
>
> The windows are sized so a paid tier's worst month — every window of both pools exhausted
> for 31 days, plus the per-student absorbed budget (5% of the 5-day window) — costs at most
> half its price: `6.2 × (general_5d + web_search_5d + absorbed_5d) × $0.001`. The simulator
> (`economics/`) now reads the same price catalog and simulates exactly these windows.

---

> ## ⚠ Superseded by measurement, 2026-09-22
>
> **Every ASSUMED figure in §1 and §2 has been measured, and each one was wrong — and §5's
> and §10's tier tables inherit those figures, so they are superseded too.** This
> document remains as the record of how the model was first built — the derivation is
> sound, the inputs were placeholders, and it said so. What it must no longer be used for
> is a current number.
>
> | | This document | Measured |
> |---|---|---|
> | Low-reasoning message, token shape | ASSUMED 800 in / 700 out | 2,609 in / 433 cached / 3,199 out |
> | Low-reasoning message, cost | $0.00019 | **$0.000739** — the peg was 4.25× too low |
> | Medium multiplier | ASSUMED ≈2.5× | **1.30×** |
> | High multiplier | ASSUMED ≈6× | **1.91×** |
> | `w_aux` | 0.4, later 1.2 | **0.8075** |
> | Safety margin | ASSUMED 35% | **19.07%**, computed from observed variance and tail risk |
> | Input price | $0.08/M | **$0.06/M** — corrected 2026-09-10 |
>
> The live numbers are in `config/base.py`; the measurement and its method are in
> `eval/economics/REPORT.md`, over 648 production turns in both languages.
>
> **§5's monthly COGS ceilings are no longer unsourced** (derived 2026-09-22, §5.1). Mach's
> $2.50 and Escape's $6.00 are corroborated by two independent benchmarks and are
> conservative against the AI-native gross-margin band; Idle's $1.00 is supported only
> above ~8% freemium conversion, with $0.30–$0.50 the base-case range. The "1.95× over the
> ceiling" reading is resolved in §5.1.1: it describes a student who exhausts every window,
> while the population average sits at $0.52 / $0.59 / $0.63 — inside every ceiling.

---

## §1. The real inference cost of an Eulen interaction

### 1.1 The priced input

**Observed** — `doc/INFERENCE_PROVIDER_COMPARISON.md` §2.3, sourced from OpenRouter's live
provider telemetry (2026-08-19): **DeepInfra serving DeepSeek-V4-Flash-0731 at $0.08/M input
tokens, $0.18/M output tokens**, 97.43% measured uptime. This is the recommended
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

**This is the baseline unit cost — $0.00019/message.** Against the self-hosted RunPod A100 proxy
of $0.003/message (`USAGE_LIMIT_RESEARCH.md` §4.3, Step 1), that is a **~15.8× difference**.

### 1.4 Why the two numbers are this different — a real mechanism, not an error

**Inference.** The RunPod estimate priced a *dedicated GPU pod Eulen would own and pay for
whether it's busy or not* — its cost is dominated by the assumed duty-cycle discount (§2.1 of
`USAGE_LIMIT_RESEARCH.md`: "spiky, low-concurrency workloads... run 3x to 5x worse than published
peak throughput"), because a single company's own traffic, especially pre-launch, rarely keeps a
dedicated GPU busy. DeepInfra's price, by contrast, is a **shared, multi-tenant serving price** —
DeepInfra pools demand across every customer running DeepSeek-V4-Flash through them, keeping their
own GPUs busy at a utilization Eulen alone could not achieve at launch scale. That is the whole
economic case for a managed provider: **the provider's scale absorbs the utilization risk a
young, low-traffic product would otherwise pay for directly.**

The gap is a function of scale, not of the technology. At many thousands of concurrent users
keeping a dedicated pod genuinely busy, self-hosted economics improve substantially and could
plausibly beat a managed provider's margin — which is why `economics/` keeps a self-hosted
configuration available as a comparison (§10.1), even though Eulen does not self-host and has no
plan to.

---

## §2. Cost of different Eulen action types

### 2.1 Method: proportional credit weighting

Same method as `USAGE_LIMIT_RESEARCH.md` Part 3.2 — `credit_cost(action) = real_cost(action) /
baseline_unit_cost` — computed against the $0.00019 baseline. Multipliers for Medium/High
reasoning are ASSUMED, no better data existing yet: Medium ≈ 2.5× Low's token volume, High ≈ 6×.

### 2.2 The table

| Action | Cost basis | Cost estimate | Basis label | Credit weight |
|---|---|---|---|---|
| **Low-reasoning message** | DeepInfra, §1.3 | $0.00019 | **Observed** price; **ASSUMED** token count | **1** |
| **Medium-reasoning message** | Same, ASSUMED 2.5× tokens | $0.000475 | **Observed** price; **ASSUMED** multiplier | **2.5** |
| **High-reasoning message** | Same, ASSUMED 6× tokens | $0.00114 | **Observed** price; **ASSUMED** multiplier | **6** |
| **Web search call** | Tavily/Brave, `ACADEMIC_SOURCE_RESEARCH.md` §4.2 | ≈$0.006 | **Observed** API price | **≈32** |
| **Attachment processing** | Firecrawl, `ACADEMIC_SOURCE_RESEARCH.md` §4.1 | ≈$0.016 | **Observed** per-page price; **ASSUMED** page count | **≈84** |
| **Deep Research (stale, Elicit-backed basis)** | Elicit Pro seat amortized, `ELICIT_RESEARCH.md` §10 — **Elicit is removed as a dependency, 2026-09-18** (`EULEN_BACKEND_ARCHITECTURE.md` §33.2 item 1); this basis is bookkeeping pending re-derivation (item 2), not a live estimate | ≈$0.49 | **ASSUMED** entirely — no per-call Elicit price ever existed, and no seat is being bought | **≈2,579** |
| **Council deliberation** | 5× High-reasoning-equivalent | ≈$0.0057 | **ASSUMED** agent count | **≈30** |

### 2.3 The finding this table surfaces, unprompted but important

**Inference.** Web search and attachment processing are priced by third-party APIs unrelated to
which LLM provider Eulen uses for chat, so their real dollar cost is independent of the chat
baseline they are measured against. **This means credit-weight ratios are only meaningful
relative to whatever baseline action is currently cheapest** — if Eulen's own inference cost ever
changes (a provider or model switch for ordinary vendor reasons), every non-chat action's
*relative* credit cost swings even though its *real dollar cost* did not move. Two practical
implications: (1) **internal cost accounting should track real dollars per
action, not credits, as the source of truth** — credits are a user-facing abstraction, not the
ledger Eulen's own margin math should run on; (2) **a "1 credit = 1 cheap chat message" peg
produces very large numbers for expensive actions** (Deep Research at ~2,600 credits is not a
typo) — worth considering, purely as a UX/presentation question and not a math one, whether
user-facing credit units should be rescaled (e.g., "1 credit = 100 baseline messages") so the
numbers feel human-scaled rather than technically accurate but visually alarming. This is a
product-copy decision, not resolved here.

### 2.4 A finding that holds regardless of which baseline is used

**Inference.** At either cost basis — managed-provider or self-hosted-proxy — Deep Research is
roughly **400–500× more expensive per call than an ordinary Low-reasoning message.** This ratio was
stable because it came from an external-seat pricing basis rather than from Eulen's chat-inference
cost — that basis is now stale (Elicit is removed as a dependency, 2026-09-18, pending
re-derivation per `EULEN_BACKEND_ARCHITECTURE.md` §33.2 item 2) — which
is exactly why §5 below finds Deep Research structurally unaffordable on Idle's budget under
either cost basis. The magnitude may move once re-derived; the shape of the finding — an
externally-priced action dwarfing chat inference — is not an artifact of which provider is priced.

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

> This section is the derivation method. The live figures it produces are generated by
> `economics/` and reported in §10.4 — check the generated report
> (`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md`) first after any input change.

### 5.1 Target budget ceilings — DERIVED 2026-09-22, superseding the assumption

These were three unsourced numbers. They are now derived, cross-checked against published
benchmarks, and **two of the three survive unchanged**.

| Tier | Monthly COGS ceiling | Implied gross margin | Status |
|---|---|---|---|
| Idle (free) | **$1.00** — retained, but see below | n/a (this is CAC, not margin) | **Supported only at the optimistic end** |
| Mach ($10/mo) | **$2.50** | 75% | **Corroborated, and conservative** |
| Escape ($30/mo) | **$6.00** | 80% | **Corroborated, and conservative** |

**The paid tiers, by three independent methods.**

| Tier | (a) target GM | (b) inference ≈ 23% of revenue | (c) AI-native GM band 50–60% |
|---|---|---|---|
| Mach ($10) | $2.50 | **$2.30** | $4.00 – $5.00 |
| Escape ($30) | $6.00 | **$6.90** | $12.00 – $15.00 |

Method (b) is the industry figure for what inference actually consumes of AI product
revenue; method (c) is the gross-margin band AI-native companies are reported to operate
in, against roughly 80% for traditional SaaS and 60–79% for AI-*enabled* products.
Eulen is AI-native — inference *is* the product — so (c) is the relevant band, and the
existing ceilings sit **well inside it**: 75% and 80% gross margins are considerably more
conservative than the 50–60% the category achieves. Method (a) and method (b) agree to
within 8%. **[EVIDENCE — ICONIQ/CloudZero 2026 AI gross-margin benchmarks]**

**The free tier is not a margin question and never was.** Idle earns nothing, so its
ceiling is a customer-acquisition cost: what Eulen may spend serving free students to
acquire one paying one. At Mach's 75% margin a subscriber contributes $7.50/month of gross
profit, and the standard LTV:CAC ≥ 3:1 rule gives:

| Freemium conversion | Paid life | LTV (gross profit) | Allowable CAC | Per free user-month* |
|---|---|---|---|---|
| 2% | 6 mo | $45 | $15 | **$0.10** |
| 3% | 12 mo | $90 | $30 | **$0.30** |
| 5% | 12 mo | $90 | $30 | **$0.50** |
| 8% | 12 mo | $90 | $30 | **$0.80** |

_* assuming a free student stays about three months before converting or churning._

Published freemium conversion sits at **2–5% base case**, 6–8% "great", 8–15% top
quartile. **So $1.00/user/month is supported only above roughly 8% conversion with a
12-month paid life** — the top-quartile corner of the benchmark. The defensible base-case
range is **$0.30–$0.50**.

**What Eulen actually spends is inside that range.** Measured against the simulator's own
usage distribution (lognormal, median 3.7 messages/day, P95:P50 = 11, from NBER/OpenAI
observed data) and this repository's measured per-turn cost, the **population-average**
Idle student costs **$0.52/month** — at the top of the base-case allowance, and half the
stated ceiling.

**[DERIVED — flagged, not changed.]** The ceiling is retained at $1.00 because the two
inputs that would move it — Eulen's real freemium conversion and a student's real paid
lifetime — cannot be known before launch, and replacing one unmeasurable number with
another is not an improvement. What has changed is that the number now has a derivation, a
sensitivity, and a named condition under which it is wrong: **if conversion lands below 5%,
Idle's ceiling should fall to $0.50.**

### 5.1.1 A ceiling is a budget or a guard, and these were being read as both

The "every tier delivers 1.95× what its ceiling supports" finding in
`eval/economics/REPORT.md` §5.1 is a statement about a student who **exhausts every
window**. Total COGS does not follow that student; it follows the population average.
Against the same usage distribution:

| Tier | Ceiling | Median student | **Population mean** | P95 student | Fully-exhausting student |
|---|---|---|---|---|---|
| Idle | $1.00 | $0.22 | **$0.52** | $2.45 | $3.07 |
| Mach | $2.50 | $0.22 | **$0.59** | $2.45 | $7.67 |
| Escape | $6.00 | $0.22 | **$0.63** | $2.45 | $18.41 |

**Every tier is comfortably inside its ceiling on the average, and over it at the
maximum** — which is the correct and intended shape for a capacity guard. §5.2's
derivation sizes the buckets so the *worst case* is bounded; §5.1's ceilings describe the
*budget*. Both are right; conflating them is what produced an alarming ratio out of a
healthy system.

### 5.2 Monthly credit budget

```
credits(tier) = COGS_ceiling(tier) / cost_per_credit
```

The divisor is the **safety-margin-inclusive** cost per credit — $0.00019 padded by the 35%
margin §8 argues for and §10.2 sets, giving **$0.000257/credit**:

| Tier | Monthly COGS ceiling | Monthly credit budget |
|---|---|---|
| Idle | $1.00 | **3,899 credits** |
| Mach | $2.50 | **9,747 credits** |
| Escape | $6.00 | **23,392 credits** |

Tier multipliers are ratios of the same ASSUMED margin targets and are independent of the cost
basis: **~2.5× Mach vs. Idle, ~6× Escape vs. Idle** — consistent with `AIMWARE_CONCEPT.md`
§4.9.2's usage-limit multiplier scaling up per tier.

### 5.3 Split across the 5h/5d dual window

The monthly budget is split into a 5-day bucket (a sizing anchor, not six discrete resets) and a
5-hour bucket sized as a fraction of it, at a 5-day:5-hour ratio of **3.25×** (§10.3 derives that
ratio against real benchmarks). The exact split fractions live in
`economics/eulen_economics/providers.py`'s `default_tiers()`; the buckets they produce:

| Tier | 5-day window (credits) | 5-hour window (credits) |
|---|---|---|
| Idle | **950** | **292** |
| Mach | **2,376** | **731** |
| Escape | **5,702** | **1,754** |

### 5.4 Reading these back into real actions — and a real tension this surfaces

At Idle's 292-credit 5-hour window: **292 Low-reasoning messages**, or roughly 117 Medium, or
roughly 48 High — genuinely generous for one real study session.

**But Deep Research (≈2,579 credits) does not fit inside Idle's entire 5-day budget (950
credits), or even Mach's (2,376 credits)** — only Escape's 5-day budget (5,702 credits) covers
it, and only for about two calls. This is the §2.4 finding playing out concretely: because Deep
Research's cost was driven by an external pricing basis (unaffected by which LLM provider Eulen
uses) that is now stale pending re-derivation without the Elicit seat it assumed, **cheap chat
inference does not make Deep Research proportionally more affordable** — the
cheaper the chat baseline, the starker the gap. This is either confirmation that gating Deep
Research off Idle and rationing it tightly
even on Mach is correct (consistent with the already-decided entitlement matrix), or a signal that
the ASSUMED, now-orphaned $0.49/call basis or the assumed monthly budgets need real figures before this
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

### 6.3 The managed-provider wrinkle worth naming

**Inference.** Eulen does not provision its own GPU capacity — DeepInfra's shared infrastructure
absorbs that. This is a real relief (Eulen isn't on the hook for over- or under-provisioning its
own hardware for an exam-week spike it can't yet size precisely) but it moves the risk rather
than removing it: **Eulen is exposed to DeepInfra's own concurrency limits and uptime during its
peak.** The concurrency limit is a published default of **200 concurrent requests per model**
(`docs.deepinfra.com/account/rate-limits`), adopted directly as §20.2's account ceiling — so the
figure is documented, not the open unknown this section once flagged. What this document surfaces
but cannot resolve alone is demand-side: whether Eulen's projected peak sits beneath that per-model
ceiling at each scale, and where it would not, arranging a raised limit via support ahead of a known
exam-period spike.

### 6.4 Direct answer to which risk matters more

**The aggregate/concurrent case, by a wide margin.** The per-user case carries zero forecasting
uncertainty once credit values are set (§4); the aggregate case is genuinely open, depends on
real business inputs this document doesn't have, and is structurally the kind of risk that doesn't
average out at Eulen's likely launch scale. **Recommendation: weight capacity/concurrency modeling
at least as heavily as further refinement of the per-credit arithmetic in §5** — the arithmetic
answers "is any one user's maximum bill acceptable," which is the less dangerous of the two
questions Eulen actually faces.

---

## §7. Subscription prices and margin — given fixed prices, not solved for them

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
`USAGE_LIMIT_RESEARCH.md`'s own version is. **The real question this section can't answer
without founder input is whether 75%/80% are the right targets** for a managed-provider AI
product at Eulen's stage — that's a business judgment call, not a research finding.

---

## §8. Safety margin

> **The safety margin is 35%** (§10.2). This section is the reasoning behind having one at all,
> and behind the range 35% sits in.

**Inference, synthesizing considerations raised across all three source documents.** A
responsible credit allowance should not be computed
directly against the raw §1–§2 cost figures — it should include headroom for:

- **Provider price changes.** `doc/INFERENCE_PROVIDER_COMPARISON.md` §4.3 notes DeepSeek's own
  pricing changed twice in the two weeks before that report was written, and flags peak/off-peak
  billing pass-through as unconfirmed for any reseller. Managed-provider pricing should be
  treated as **volatile**, not fixed.
- **Retries.** A failed generation that gets retried consumes real tokens twice; §1–§2's costs
  assume one clean pass per action.
- **Caching differences.** DeepInfra and other resellers' pricing tables (§2.3 of
  `INFERENCE_PROVIDER_COMPARISON.md`) include separate, lower cached-input rates this document
  did not build into its baseline calculation (§1.3 uses the non-cached input rate throughout) —
  real caching behavior could make actual costs lower than this document's estimate, which is a
  conservative-direction gap, not a risk-increasing one.
- **Other operational costs not modeled here** — the web-search and attachment-processing APIs
  (§2.2) are the only non-chat costs priced in this document; Eulen's broader infrastructure
  (the identity service, Tinybird, hosting, the memory layer's own LLM-mediated write path from
  `EULEN_MEMORY_ARCHITECTURE.md`) all draw real cost this document does not attempt to allocate
  into a per-credit figure.

**Recommendation, consistent with the structural-engineering precedent
`USAGE_FORECASTING_METHODOLOGY.md` §4.1 found (2–2.5× "factor of safety" for common applications,
4× for critical components):** apply a **padding percentage to the cost-per-credit figure before
dividing into the budget**, not to the final credit count — i.e., compute allowances against
`cost_per_credit × (1 + safety_margin)` rather than the raw §1.3 figure. The defensible range
given the volatility flagged above is a **20–50% pad** — this document's own reasoned judgment,
not a sourced number. The founders set **35%**, the midpoint of that range (§10.2), which is what
`economics/` applies and what produces the $0.000257/credit figure §5.2 divides by.

---

## §9. What remains a labeled placeholder

Every one of the following is still an ASSUMED input rather than an observed one, and nothing in
this document pretends otherwise:

- Real target free-tier COGS ceiling and real target paid-tier gross margins (ASSUMED
  $1.00 flat / 75% / 80%, §5.1, §7).
- Real average token volume per Low/Medium/High-reasoning message (ASSUMED 1,500 /
  3,750 / 9,000 total tokens, §1.2, §2.2) — tested against real comparable-product data in §10.3
  and found generous rather than thin, but still not Eulen's own telemetry.
- Real expected Deep Research and Council call volume per active user (ASSUMED, §2.2) —
  this one matters more than it might look, given §5.4's finding that Deep Research's affordability
  is highly sensitive to this input.
- ~~Whether a beta/pilot cohort is planned before general availability~~
  (`USAGE_FORECASTING_METHODOLOGY.md` §2.4) — **the engineering plan contains no closed beta
  phase** (`EULEN_BACKEND_IMPLEMENTATION_PLAN.md` §0.2, founder 2026-08-21); a go-to-market
  pilot cohort is not decided anywhere and stays a founder question. It remains the only method
  identified in this research program capable of producing real Eulen-specific usage data before
  full launch, so until one exists the model rests on comparable-product benchmarks.
- **DeepInfra's own concurrent-request ceiling** (§6.3, §11.2) — a provider-side figure, not
  something the growth model can supply. **Resolved**: DeepInfra documents a default of **200
  concurrent requests per model** (`docs.deepinfra.com/account/rate-limits`), which §20.2 adopts
  directly as the account ceiling (`AIMWARE_CONCEPT.md` §4.8.1). What remains demand-side is whether
  Eulen's projected peak stays beneath it at each adoption milestone.

Two further questions this document had left open at their source in `AIMWARE_CONCEPT.md` are
resolved there as of 2026-08-20:

- The provider/model pairing is now fixed: DeepInfra serving DeepSeek-V4-Flash-0731 is a
  `[DECIDED]` architectural commitment, not a live, economics-tracked operational detail
  (`AIMWARE_CONCEPT.md` §4.2.1).
- The context-window ceiling is fixed at exactly **256K tokens** — a deliberate conservative floor
  below the serving model's larger native window (1,048,576 tokens) (`AIMWARE_CONCEPT.md` §4.2.3).

None of these are guessed at above. Where a number appears in this document without one of these
inputs, it is because it was computed transparently from a real, cited source (DeepInfra's actual
pricing, the actual algorithm/methodology recommendations) — never invented to fill a gap.

---

## §10. The usage-limit decision record

**This section is the peg-era record of Eulen's credit values and of the decisions behind
them** (`AIMWARE_CONCEPT.md` §4.8.1). The credit magnitudes below were superseded by the
fixed-dollar credit on 2026-09-27 (the banner at the top of this document, and §10.4); read them as
history. The reasoning about window sizing, and the retained product decisions (Council's
Escape-exclusivity, Deep Research's Mach/Escape split, the 3.25× bucket ratio), are what remain
useful. §1–§9 above carry the cost method and flag every input
that is still an assumption. This section rests on two things that method alone does not give:
(1) an executable, tested simulation package that measures the *consequences* of a candidate set
of inputs rather than computing them once by hand, and (2) real external comparable-product
benchmarks — real usage data doesn't exist pre-launch, but real *comparable* usage data does, and
the model is finishable on that basis rather than waiting indefinitely for Eulen's own
telemetry.

### 10.1 The executable model

`eulen-backend/economics/` (Python, Pydantic-validated, 30/30 tests passing) is now the source of
truth for any future recalibration of these numbers; this document's §1–§8 arithmetic is the
*method* explanation, not where the live numbers live. Every
economically meaningful parameter (provider, model, pricing, action costs, bucket-split fractions,
tier entitlements, safety margin, overage markup) is a field on one swappable, immutable
`EulenEconomicConfig` object; switching providers is `.with_provider(...)` — a config change, not
an architectural one, exactly as the founder required. DeepInfra is the active default; a
self-hosted RunPod configuration is retained alongside it purely as a hypothetical capacity/cost
comparison and as general configurable-infrastructure flexibility, not as a plan. Running
`python economics/run.py` regenerates `economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` from current
inputs; that generated report, not this document, is the number to check first after any future input
change.

### 10.2 The decisions behind these numbers

- **Safety margin: 35% padding on cost-per-credit** (§8's 20–50% range, founder-selected midpoint).
- **Overage markup: 1.4×** — a modest markup, not sold at cost, within the founder-approved 1.3–1.5×
  range. Simulated effect: closes most of the Deep-Research-on-Mach heavy-usage margin gap (naive
  57–61% true margin without it, ~75–77% with it) without being a punitive rate.
- **Limits are sized generously against real DeepInfra economics**, rather than being held back
  against a hypothetical alternative cost basis Eulen does not operate on.
- **Council stays Escape-exclusive** (already the working assumption; now economically confirmed,
  not just asserted) — simulated margin impact is negligible (within ±0.1 percentage points) on both
  Mach and Escape, meaning this is a pure product/positioning decision, not a cost-driven one.
- **Deep Research's "limited on Mach / full on Escape" split is economically necessary, not just a
  tier-differentiation convention** — simulated under heavy usage, unrestricted Deep Research access
  on Mach costs roughly 21 percentage points of gross margin (75.3% with the feature vs. 96.6%
  without it), which would push Mach materially below its 75% target. This validates the entitlement
  matrix's existing "Limited" framing (`AIMWARE_CONCEPT.md` §4.9.2) with a real number behind it for
  the first time.
- **The 5-day:5-hour bucket ratio is 3.25×** (§10.3) — deliberately widened from a first-pass
  2.222× split that the benchmark research found too tight for a realistic multi-day exam period.

### 10.3 The sufficiency evaluation behind the bucket ratio

The founder's directive was explicit: don't declare these numbers final or provisional by default —
determine whether the Mach allowance is actually *sufficient* for real student usage, using real
external comparable-product benchmarks where Eulen has none of its own.
`doc/COMPARABLE_USAGE_BENCHMARKS.md` did that research (WildChat and
LMSYS-Chat-1M's real conversation-log datasets, LearnLM/Chrysalis tutoring-specific studies, a Harvard
AI-tutoring session-duration pre-print, and — the single most load-bearing comparable found —
OpenAI's own real, telemetry-tuned ChatGPT Plus rolling-window rate limit). Its four-scenario
verdict, applied here:

| Scenario | Real-benchmark estimate | Against Mach's 731-credit 5-hour window | Verdict |
|---|---|---|---|
| Normal daily session | 15–35 messages (Harvard 45–70 min session × plausible exchange cadence) | ~15–88 credits (Low–Medium) | Trivially sufficient |
| Moderate-to-heavy session | 60–120 messages | ~60–300 credits (Low–Medium) | Comfortably sufficient |
| Exam-night cram (single 5h window) | 100–250 messages (independently cross-checked against OpenAI's own rate-scaled 5-hour equivalent, ~250–270) | 100–250 credits at Low; ~1,500 credits at High | **Sufficient at Low/Medium; binds under sustained High-reasoning use** |
| Several consecutive heavy days (5-day window) | 4–5 heavy nights × 100–250 msgs/night = 400–1,250 credits | Against Mach's 2,376-credit 5-day bucket: 52.6% consumed at the upper end | **Sufficient — and the reason the 5-day:5-hour ratio is set where it is** |

**Two structural findings from the same research pass, both directly load-bearing for this
document's own §1.2 and §5.3:**

1. **The token-per-message assumptions are, if anything, generous, not thin.** Real general-chat data
   (WildChat, LMSYS-Chat-1M) brackets an ordinary exchange at ~280–740 total tokens; every real
   assistant-response figure found across this entire research pass came in at or below Eulen's
   700-output-token ASSUMED baseline. §1.2/§2.2's token assumptions stand — tested against real
   data and held up.
2. **The 5-hour window is generously, not thinly, sized** — Mach's 731-credit allowance sits
   at roughly 2.7–4.5× a directly comparable real competitor's own telemetry-tuned rate limit
   (OpenAI ChatGPT Plus, rate-scaled to a 5-hour window), for a nominally pricier tier ($20/mo Plus
   vs. $10/mo Mach). The 5-hour bucket is deliberately left alone — shrinking it would remove real
   headroom the research confirmed is used productively (a High-reasoning-heavy single-window
   cram session is the one place the 5-hour number is *already* the binding constraint, not slack
   to cut).

**Where that lands, in `economics/eulen_economics/providers.py`'s `default_tiers()`:** the sizing
work goes into the 5-day bucket rather than the 5-hour one. The
`bucket_5d_fraction_of_monthly` / `bucket_5h_fraction_of_5d` split is solved for a 5-day:5-hour
ratio of **3.25×** — the midpoint of the benchmark document's own recommended 3.0–3.5× range —
holding the 5-hour bucket at the size the research validated. Against the upper-range multi-day
scenario, 1,250 credits out of Mach's 2,376-credit 5-day bucket is **52.6% consumed**, leaving
real margin for a second exam clustered in the same rolling window, non-cram usage earlier in the
week, or any Medium/High-reasoning mix.

### 10.4 Final numbers

> **Superseded 2026-09-27** by the fixed-dollar credit — Idle 123/400, Mach 203/660, Escape
> 627/2,040 at $0.001 of cost per credit (the banner at the top of this document). The table
> below is the first derivation, kept as the record.

Generated by `economics/run.py` against DeepInfra pricing, a 35% safety margin, a 1.4×
overage markup, and the 3.25× bucket ratio — full report at
`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md`:

| Tier | 5-hour bucket (credits) | 5-day bucket (credits) | Cost/credit (safety-margin-inclusive) |
|---|---|---|---|
| Idle | 292 | 950 | $0.000257 |
| Mach | 731 | 2,376 | $0.000257 |
| Escape | 1,754 | 5,702 | $0.000257 |

Simulated margins hold at healthy levels across expected, heavy, and exam-period-peak usage
profiles after this change (true margin, including overage revenue): Mach 75.6–90.2%, Escape
88.4–95.9%, depending on profile — see the generated report's §4 for the full breakdown by
profile and for the naive-vs-true margin distinction.

---

## §11. Growth, concurrency and institutional pricing

Three things §10's per-user arithmetic does not settle: what basis the model runs on until real
Eulen traffic exists, how much aggregate capacity adoption implies, and what an institutional
seat can be discounted to.

### 11.1 Real Eulen-specific traffic — deferred by design, not a gap

**Founder direction:** real usage data must remain deferred until Eulen is live and generating it —
and its absence should **not** be treated as a reason to block or hedge any current pricing/financial
decision. Reasonable external benchmarks and modeled assumptions are the standing basis for every
number in this document until real data exists.

This is the posture §3, §10.3, and `doc/COMPARABLE_USAGE_BENCHMARKS.md` all run on, stated
explicitly. The recalibration trigger — first 30 days of production, or first 1,000 active users,
whichever comes first — is the point at which real data *should* start informing this model, not
a precondition for treating the model as usable before then.

### 11.2 Aggregate/concurrent capacity — a real Jordan growth model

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

**Concurrency and infrastructure sizing at each milestone.** The concurrency and peak-session
figures below are live and provider-independent — they depend on how much load there is, not on
who serves it. The RunPod pod-count and cost columns are a **hypothetical self-hosted capacity
comparison**, not a planning figure: Eulen does not self-host. Both are computed by feeding each
scenario's active-user count through the same `aggregate.py` estimator already used for the
single-cohort illustration in Sec 8 of the generated report, holding `fraction_active_in_peak_window
= 0.15` and the seasonal exam-period multiplier `2.35×` (already Observed/cited from the
Quizlet/Google Trends study, §3 above) constant across all milestones. RunPod pod counts and monthly
infra cost reuse `providers.py`'s existing, already-flagged 32B-class-model throughput proxy
(577 tokens/sec peak, 3.0× duty-cycle discount → ~192 effective tokens/sec/pod) — **no dedicated
throughput benchmarking underpins them**, and none is owed, since there is no self-hosted
deployment for it to serve. Full table:
`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` §9. Selected milestones:

| Scenario | Milestone | Active users | Peak concurrent sessions | RunPod pods (hypothetical) | RunPod monthly cost (hypothetical) |
|---|---|---|---|---|---|
| Conservative | Year 1 | 4,800 | 1,692 | 66 | ~$67,016 |
| Base | Year 1 | 14,400 | 5,076 | 198 | ~$201,048 |
| Base | Mature | 120,002 | 42,301 | 1,650 | ~$1,675,402 |
| Optimistic | Mature | 240,004 | 84,601 | 3,300 | ~$3,350,804 |

**Reading this honestly:** the RunPod pod counts and dollar figures are a **capacity-accounting
exercise, not a validated infrastructure budget** — they inherit every caveat the underlying proxy
carries (a 32B-class-model benchmark rather than any Eulen-specific measurement; an ASSUMED
3×–5× duty-cycle discount). Their value is directional and comparative: they show infra needs scale
roughly linearly with the adoption scenario (as expected, since concurrency is a linear function of
active users at fixed behavioral assumptions), and they give a first-order sense of what
self-hosting this load would cost (tens of pods at a modest Year-1 cohort, low thousands at
Optimistic maturity).

**The capacity question that actually binds Eulen is DeepInfra's, not a pod count.** DeepInfra
publishes a default of **200 concurrent requests per model**
(`docs.deepinfra.com/account/rate-limits`), adopted directly as §20.2's account ceiling, so the
provider-side headroom is a documented figure rather than the open unknown this section once
flagged. What this growth model cannot supply is the *demand-side* fit: whether the peak-session
projections above stay beneath that per-model ceiling at each adoption milestone, and — where they
would not — at what scale a raised limit should be arranged before a known exam-period spike.

### 11.3 Institutional volume-discount schedule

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
COGS breakeven, with real headroom for the uncosted operational overhead §8 already names (the
identity service/Tinybird/hosting, the memory layer's own LLM-mediated write path), against a retail heavy-usage
baseline of 76.4% (Mach) / 89.1% (Escape).

**The finding, stated plainly because it's the honest one, not the expected one: cost is not the
binding constraint on institutional discounting at current DeepInfra economics.** The
sweep (`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` §10) shows Mach clearing the 50% floor up to
a **90% discount** (margin 50.2% at $1.00/seat/mo) and Escape clearing it at every discount tested up
to 90% (margin 59.7%). This is §0's headline finding carried through to its logical conclusion:
**the current cost structure gives far more discount headroom than any realistic institutional
deal would ever use.**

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

**The one caveat worth carrying.** This schedule is derived against the current cost basis, and
institutional seats are annual (`AIMWARE_CONCEPT.md` §4.9.3), so a mid-contract change in the
underlying provider or model would land inside a committed term. Re-check the schedule whenever
that cost basis changes for ordinary vendor reasons — the same diligence any cost-derived pricing
decision warrants.
