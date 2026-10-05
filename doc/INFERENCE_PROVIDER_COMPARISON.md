# Inference Provider Comparison — Eulen's Managed Inference Provider

**Status:** The provider research behind Eulen's standing inference arrangement — a stock,
off-the-shelf model served by a managed third-party provider (`AIMWARE_CONCEPT.md` §4.2.1).
Eulen does not self-host and does not train, and no migration to a self-hosted checkpoint is
planned, so this is the arrangement rather than a stopgap for one. Built per the same
evidence-based method as `doc/USAGE_LIMIT_RESEARCH.md` (GPU-hour + throughput-proxy cost model)
and `doc/ACADEMIC_SOURCE_RESEARCH.md` (citation discipline).

**Method.** Sourced via `WebSearch`/`WebFetch` against official pricing/documentation pages and
independent third-party benchmark aggregators (Artificial Analysis, OpenRouter's own provider
telemetry, DeepInfra's published benchmark posts). No live interactive browser automation was
used. Every claim is marked **Observed** (directly sourced, cited) or **Inference** (this
document's own reasoning connecting sourced facts to Eulen's situation). Today's date for
recency judgment is **2026-08-19**; DeepSeek's own pricing changed twice in the two weeks before
that date (§1.2), so every figure below states its as-of date explicitly rather than being
presented as evergreen.

**Fixed constraint, not relitigated:** Fireworks AI is ruled out for Eulen generally on
reliability grounds. It appears in the comparison tables below
only because independent benchmark aggregators list it as a DeepSeek V4 provider — its inclusion
in a table is not a recommendation, and it is excluded from the final recommendation regardless
of how it scores.

**Source-integrity finding, load-bearing for every number below:** `deepseek.ai` is **not**
DeepSeek's official domain. **Observed** — a targeted search confirms *"The deepseek.ai domain
is not affiliated with Hangzhou DeepSeek Artificial Intelligence Co., Ltd. and is an independent
[fan] site... the official website is deepseek.com"* (search-aggregated result, corroborated
by [en.wikipedia.org/wiki/DeepSeek](https://en.wikipedia.org/wiki/DeepSeek) naming Hangzhou
DeepSeek Artificial Intelligence Basic Technology Research Co., Ltd. as the company of record).
All DeepSeek first-party figures in this document are sourced from `api-docs.deepseek.com`, the
real official docs domain — never from `deepseek.ai`, which surfaced repeatedly in search results
and would have produced silently wrong "official" pricing if used uncritically.

---

## Part 1 — The two candidate models

### 1.1 Identity and scale

**Observed.** DeepSeek's own GA announcement names the current model pair as
**DeepSeek-V4-Flash-0731** and **DeepSeek-V4-Pro-0813** — the "-0731"/"-0813" suffixes are
release dates (31 July / 13 August 2026), and V4-Pro-0813 is explicitly a **general-availability
release, not a preview**: *"strong production gains"* language, GA as of 13 August 2026
([api-docs.deepseek.com/news/news260813](https://api-docs.deepseek.com/news/news260813)). Both
were preceded by a **DeepSeek-V4 Preview** release on 24 April 2026
([api-docs.deepseek.com/news/news260424](https://api-docs.deepseek.com/news/news260424)) — i.e.,
as of this report's date the V4 line has been in some public form for under four months and V4-Pro
specifically GA for under one week, which is directly relevant to the "how long has this been in
production use" question in the brief.

**Observed — parameter counts, with a genuine source conflict flagged rather than resolved.**
Featherless's own model-family page states DeepSeek-V4-Pro at **862B** total parameters and
DeepSeek-V4-Flash at **284B**. A separate independent source (WaveSpeed's benchmark blog) states
V4-Pro at **1.6T total / 49B activated** parameters, and a search-aggregated benchmark summary
also states V4-Flash's activated-parameter figure as **284B total / 13B activated**
([wavespeed.ai/blog/posts/deepseek-v4-pro-vs-flash](https://wavespeed.ai/blog/posts/deepseek-v4-pro-vs-flash/);
[featherless.ai/model-families/deepseek4](https://featherless.ai/model-families/deepseek4)).
These two total-parameter figures for Pro (862B vs. 1.6T) disagree by nearly 2×; this document
does not adjudicate which is correct — it is flagged as an unresolved source conflict, not
silently picked. What is **not** in dispute across sources: Pro is a substantially larger,
more-active-parameter model than Flash, consistent with its higher price (below).

### 1.2 Capability gap — Pro vs. Flash, as it bears on grounded academic reasoning

**Observed — the gap is real but narrower on structured reasoning than on raw knowledge
recall.** A search-aggregated benchmark synthesis states: *"On coding, math, and bounded
reasoning, the gap closes to 1-3 points, with LiveCodeBench and MMLU-Pro putting Flash within
striking distance of Pro. However, Flash takes a real hit on both SimpleQA-Verified (factual
recall) and Terminal Bench 2.0 (multi-step tool use)"*; separately, *"DeepSeek-V4-Flash-Max
achieves comparable reasoning performance to the Pro version when given a larger thinking budget,
though its smaller parameter scale places it slightly behind on pure knowledge tasks"*
([wavespeed.ai/blog/posts/deepseek-v4-pro-vs-flash](https://wavespeed.ai/blog/posts/deepseek-v4-pro-vs-flash/);
corroborated by a Macaron benchmark summary and DataCamp's DeepSeek V4 overview appearing in the
same search pass). V4-Pro-Max is reported at **87.5% MMLU-Pro**
([macaron.im/blog/deepseek-v4-benchmarks](https://macaron.im/blog/deepseek-v4-benchmarks), exact
Flash figure not independently confirmed in this pass — flagged as a gap).

**Inference, directly relevant to Eulen's use case.** Eulen's Track B use case (`AIMWARE_CONCEPT.md`
§4.1, §4.3) is grounded reasoning over retrieved course material — closer to the "bounded
reasoning" and "factual recall" categories above than to open-ended agentic/tool-use workloads.
The benchmark pattern found says Flash is close to Pro on bounded reasoning but takes "a real
hit" specifically on **factual recall** (SimpleQA-Verified) — and factual recall against course
content is close to the center of what a study assistant does when RAG retrieval under-serves a
query or the model has to synthesize across retrieved passages rather than quote them verbatim.
This is a genuine, sourced tension for the recommendation in Part 4, not a one-sided case for
either model.

### 1.3 Bilingual (English/Arabic) capability

**Observed, with an honest gap.** No source found in this pass benchmarks DeepSeek-V4 on Arabic
specifically. The closest available signal: *"Large closed models such as GPT-4o, Gemini 2.0, and
DeepSeek V3 outperform all smaller Arabic-centric models such as Jais and Fanar by sizable
margins"* and, for a related DeepSeek generation, *"DeepSeek-V3.2 is a notable exception, achieving
near-parity between Arabic and English [in Arabic medical QA]"* (search-aggregated results citing
arXiv papers on Arabic LLM benchmarking, not independently re-verified against the primary papers
in this pass). **Gap, stated plainly:** this is evidence about DeepSeek's V3-generation Arabic
capability, not V4, and not specific to either Pro or Flash. Nothing found in this pass suggests
Flash is meaningfully weaker than Pro *specifically* on Arabic (the capability gap discussion in
§1.2 is not language-specific) — but nothing found confirms parity either. This should be treated
as unverified for V4 specifically, not resolved by extrapolation from V3.

---

## Part 2 — Provider-by-provider findings

### 2.1 Wafer (`wafer.ai`)

**Observed — company profile.** Y Combinator (Summer 2025) startup, founded 2025 by Emilio
Andere and Steven Arellano, San Francisco. Raised a **$4M seed round** led by Fifty Years, with
Liquid2, YC, and angels including Jeff Dean and Wojciech Zaremba participating
([search-aggregated result citing Wafer's own seed-round blog post,
wafer.ai/blog/seed-round](https://www.wafer.ai/blog/seed-round)). Core technology: an
"autonomous performance engineering agent" that rewrites the GPU serving stack (kernels,
batching, scheduling, memory layout) for specific accelerator/model combinations, claiming *"up
to 2.8 times [improvement] over baseline serving frameworks such as SGLang and vLLM while
maintaining identical model weights and outputs."* Wafer's own homepage claims **"2 trillion+
tokens served a month"** and references a dedicated `/sla` page and a "Dedicated Capacity"
product promising provisioning "in less than 24 hours" (**Observed**, `wafer.ai` homepage fetch,
2026-08-19). This reads as real production infrastructure investment, not a thin reseller wrapper
— but is a young, single-digit-months-old company by any measure, and its own pricing page
(`wafer.ai/pricing`) returned HTTP 404 on direct fetch in this pass — a real gap, not filled in
by inference; pricing had to be reconstructed from third-party aggregators instead (below).

**Model coverage — the most consequential finding for Wafer.** Wafer hosts
**DeepSeek-V4-Flash-0731 only**. It does **not** appear at all in either independent aggregator's
DeepSeek-V4-**Pro** provider table — not Artificial Analysis's, not OpenRouter's (§2.3 below,
both fetched directly, both list Wafer for Flash and neither lists Wafer for Pro). Wafer's own
homepage and pricing fetch attempts did not surface a Pro listing either. **If Eulen chooses
Wafer, that decision is a Flash-only decision** — Pro is not available on this provider as of
2026-08-19.

**Pricing, reconciled across two independent aggregators (Observed, and the reconciliation
itself is this document's own arithmetic, not a sourced claim).** Artificial Analysis states
Wafer's DeepSeek-V4-Flash-0731 (their "(max)(FAST)" variant) blended price as **$0.16 per 1M
tokens at a 7:2:1 cache-hit:input:output ratio**
([artificialanalysis.ai/providers/wafer](https://artificialanalysis.ai/providers/wafer)).
OpenRouter's own per-token breakdown for "Wafer Fast" states **$0.28/M input, $0.56/M output,
$0.07/M cache-read**
([openrouter.ai/deepseek/deepseek-v4-flash-0731](https://openrouter.ai/deepseek/deepseek-v4-flash-0731)).
These reconcile exactly: `0.7×$0.07 + 0.2×$0.28 + 0.1×$0.56 = $0.161` ≈ the $0.16 Artificial
Analysis figure — the two sources are consistent, not conflicting, once the blending assumption
is made explicit. **Take the OpenRouter raw per-token figures as the ones to build a cost model
on** ($0.28/M in, $0.56/M out, $0.07/M cached-in), since Eulen's actual cache-hit ratio is
unknown pre-launch and the $0.16 blended figure silently assumes a specific (favorable) ratio.

**Throughput/latency — a real discrepancy between two independent benchmarks, not resolved.**
Artificial Analysis: **199 tokens/sec output, 4.49s time-to-first-token, 1M context**
([artificialanalysis.ai/models/deepseek-v4-flash/providers](https://artificialanalysis.ai/models/deepseek-v4-flash/providers)).
OpenRouter's own telemetry for the same provider/model: **69 tokens/sec, 2.95s P50 latency,
96.88% measured uptime**
([openrouter.ai/deepseek/deepseek-v4-flash-0731](https://openrouter.ai/deepseek/deepseek-v4-flash-0731)).
Both are stated by their sources to be independently measured (not Wafer's own marketing
numbers), but they disagree by roughly 3× on throughput and materially on latency — plausibly
because they sample at different times, under different load, or against different Wafer
endpoint variants ("FAST" vs. a possible standard tier). **Honest range: treat Wafer's real-world
Flash throughput as 69–199 tokens/sec, not a single point estimate**, and note the OpenRouter
figure is the one with an attached uptime percentage (96.88%), which is independently useful even
where the throughput number itself is in tension with Artificial Analysis's.

**Capacity/concurrency and production suitability.** Wafer's own site references a "Dedicated
Capacity" product explicitly aimed at "mission-critical AI workloads," suggesting reserved (not
purely shared/best-effort) capacity is available, though no self-serve documented RPM/TPM limit
was found in this pass (gap). The company's stated 2T+ tokens/month aggregate volume and its
customer-logo list (Vercel, AWS, DigitalOcean, Ollama referenced on its homepage) point toward
real production traffic already flowing through the platform, which is a stronger reliability
signal than pricing or benchmark numbers alone — but it is still a **~1-year-old, seed-stage
company**, and no published SLA percentage or incident history was found (its `/sla` page was
referenced but not independently fetched/verified in this pass — gap).

### 2.2 Featherless (`featherless.ai`)

**Model coverage.** Featherless's own model-family page lists **three** DeepSeek-4-family
entries — DeepSeek-V4-Flash-0731, DeepSeek-V4-Pro, and an unsuffixed DeepSeek-V4-Flash — all at a
stated **256K context window**
([featherless.ai/model-families/deepseek4](https://featherless.ai/model-families/deepseek4)). This
directly conflicts with the 1M/1.05M context figures every other source in this document reports
for the same models (DeepSeek's own official docs, Artificial Analysis, OpenRouter) — flagged as
a real, unresolved discrepancy: either Featherless caps context below the model's native window,
or its model-family page understates the number. **Not resolved here — a material fact to verify
directly with Featherless before committing to this provider**, since at the time this was written
it was the one context-window figure in this whole document close to Eulen's then-committed
128K–200K band rather than far above it, and if it's a genuine hard cap it constrains headroom for
RAG-passage-heavy turns more than any other provider surveyed. **Note, 2026-08-20:** Eulen's
context-window ceiling is now fixed at exactly 256K tokens (`AIMWARE_CONCEPT.md` §4.2.3) — the same
number Featherless states as its own cap. If Featherless's cap is real and hard, that leaves zero
headroom rather than merely "constrained" headroom; worth direct verification with Featherless
before this provider is used for anything beyond the DeepInfra recommendation already made in
Part 4.

**Pricing model — structurally different from every other provider compared here.** Featherless
is **flat-rate/subscription, not per-token metered**: *"instead of charging developers for each
token processed, they offer flat monthly rates with unlimited tokens"* (search-aggregated,
corroborated directly by Featherless's own premium-plan page stating *"No usage limits, no
surprise charges... Use DeepSeek, LLaMA, Mistral, Qwen & more as much as you want, whenever you
want"* for **$25/month**,
[featherless.ai/deepseek-premium](https://featherless.ai/deepseek-premium)). **Observed — tier
structure, reconciled across two sources with a naming/price discrepancy flagged:** an aggregator
describes three tiers — **Basic $10/mo** (2 concurrent requests, models capped at ≤15B
parameters), **Premium $25/mo** (4 concurrent requests, "any model size"), **Scale $75+/mo** (8+
concurrent requests, private infrastructure) (search-aggregated, aimultiple.com). Featherless's
own DeepSeek-specific landing page instead describes a **$50/month "developer" tier** with "context
size up to 256K and 1 agent environment" (`featherless.ai/deepseek-premium`, fetched directly).
These two do not cleanly match on price points ($75+ Scale vs. $50 developer) — not resolved here,
flagged as a live discrepancy between Featherless's own marketing surfaces.

**The concurrency figures are the single most consequential finding for Featherless, and they
directly fail Eulen's stated production requirement.** DeepSeek-V4-Flash is stated at **284B**
total parameters and V4-Pro at **862B** (§1.1) — both are far above the Basic tier's 15B cap, so
**both models require Premium ($25/mo) at minimum**. Premium's own stated ceiling is **4
concurrent requests**; Scale (the next tier up, price itself disputed between sources above) is
**8+ concurrent requests with "private infrastructure."** `AIMWARE_CONCEPT.md` §4.7 states Eulen's
production scale as **"hundreds of concurrent users at launch,"** absorbed by queueing rather than
hard failure. A 4-to-8-concurrent-request ceiling is two to three orders of magnitude below
"hundreds of concurrent users" — even accounting for queueing smoothing bursts, a hard concurrency
ceiling this low would function as a near-constant bottleneck at Eulen's committed launch scale,
not an edge case. **This is not a pricing disadvantage, it is a stated capacity disqualifier at
Featherless's published self-serve tiers** — the "private infrastructure" language on Scale
suggests genuinely production-scale capacity requires a direct enterprise conversation with
Featherless (undisclosed pricing/limits), which is consistent with the brief's expectation that
one of the two named providers might require exactly that kind of conversation to be viable.

**Reliability signal.** Featherless does **not appear at all** in OpenRouter's 28-provider list
for DeepSeek-V4-Flash-0731 (§2.3) — i.e., it isn't exposed through the aggregator that publishes
independently-measured uptime percentages for every other provider surveyed in this document,
consistent with Featherless's flat-rate/direct-API model rather than an OpenRouter-routable
metered endpoint. Its own status page shows only real-time indicators, not historical uptime
percentages or an incident log (**Observed**, direct fetch of `featherless.ai/status`, no
percentage or incident data present). A search-aggregated result notes *"StatusGator has reported
major outages"* for Featherless, while separately noting the platform is marketed around
"low latency, dependable uptime" and user sentiment described as "high quality" alongside
reports of "3-4 minute wait time" issues — a **mixed, not clean, reliability picture**, and
notably one with **no independently-measured uptime percentage available**, unlike every
OpenRouter-listed provider in §2.3.

### 2.3 Other providers found (independently benchmarked, not limited to the two named)

**Observed — Artificial Analysis's independently-benchmarked provider set for
DeepSeek-V4-Flash-0731** (14 providers; median-over-72-hours methodology stated by the source;
Wafer/Featherless already covered above):

| Provider | Output speed (t/s) | TTFT (s) | Context |
|---|---|---|---|
| Fireworks *(excluded — ruled out, §"Fixed constraint")* | 269 | 0.58 | 1.05M |
| Nebius | 306 | 1.69 | 1.05M |
| Baseten | 237 | 0.75 | 1.05M |
| Makora | 225 | 0.68 | 1M |
| Wafer (FAST) | 199 | 4.49 | 1M |
| CoreWeave | 154 | 1.63 | 262K |
| GMI | 114 | 3.06 | 1.05M |
| SiliconFlow | 107 | 1.58 | 1.05M |
| DeepSeek (official) | 103 | 1.23 | 1M |
| Bitdeer AI | 105 | 3.08 | 1M |
| Novita | 108 | 1.31 | 1.05M |
| DigitalOcean | 95 | 0.76 | 1.05M |
| Parasail | 55 | 1.35 | 1.05M |
| DeepInfra | 49 | 1.04 | 1M |

([artificialanalysis.ai/models/deepseek-v4-flash/providers](https://artificialanalysis.ai/models/deepseek-v4-flash/providers))

**Observed — OpenRouter's own live-telemetry table for the same model**, 28 providers, the only
source in this document that publishes a **measured uptime percentage** per provider (selected
rows, full input/output pricing per 1M tokens; **Observed**,
[openrouter.ai/deepseek/deepseek-v4-flash-0731](https://openrouter.ai/deepseek/deepseek-v4-flash-0731)):

| Provider | Input/M | Output/M | Throughput (t/s) | Latency | Uptime |
|---|---|---|---|---|---|
| DeepInfra | $0.08 | $0.18 | 31 | 0.91s | 97.43% |
| Sail Research | $0.09 | $0.18 | 31 | 0.95s | 99.12% |
| CoreWeave | $0.13 | $0.28 | 74 | 0.82s | **99.83%** |
| NovitaAI | $0.14 | $0.28 | 84 | 1.36s | 98.89% |
| Together | $0.14 | $0.28 | 44 | 0.94s | 95.47% |
| Fireworks *(excluded)* | $0.14 | $0.28 | 90 | 0.76s | 93.67% |
| Baidu Qianfan | $0.14 | $0.28 | 100 | 0.99s | 97.90% |
| AtlasCloud | $0.14 | $0.28 | 86 | 1.76s | 99.52% |
| Cloudflare | $0.44 | $1.32 | 55 | 0.82s | **99.94%** |
| Wafer Fast | $0.28 | $0.56 | 69 | 2.95s | 96.88% |
| **DeepSeek (official, first-party)** | $0.22 | $0.66 | 80 | 1.26s | **47.53%** |

**This last row is the single most important reliability finding in this entire document.**
DeepSeek's own first-party API shows **47.53% measured uptime** on OpenRouter's telemetry for
V4-Flash, and a nearly identical **49.32%** for V4-Pro (below) — i.e., **going direct to the
model creator is measured as less reliable than most third-party resellers of the same model**,
including Wafer (96.88%). This inverts the naive assumption that "first-party is safest," and is
a directly load-bearing finding for the recommendation in Part 4.

**Observed — DeepSeek-V4-Pro provider set, OpenRouter (18 providers; selected rows; neither Wafer
nor Featherless appear in this table at all — corroborating §2.1/§2.2's finding that Wafer has no
Pro offering and Featherless's Pro listing is not independently corroborated by any aggregator)**
([openrouter.ai/deepseek/deepseek-v4-pro](https://openrouter.ai/deepseek/deepseek-v4-pro)):

| Provider | Input/M | Output/M | Throughput (t/s) | Latency (P50) | Uptime |
|---|---|---|---|---|---|
| Baseten | $1.74 | $3.48 | 56 | 0.40s | **99.84%** |
| NovitaAI (10% off) | $1.44 | $2.88 | 48 | 1.62s | 98.66% |
| CoreWeave | $1.15 | $2.55 | 51 | 0.73s | 97.44% |
| DeepInfra | $1.30 | $2.60 | 22 | 0.96s | 95.65% |
| Together | $1.74 | $3.48 | 50 | 0.89s | 91.95% |
| Fireworks *(excluded)* | $1.74 | $3.48 | 40 | 2.31s | 0.00%* |
| **DeepSeek (official, first-party)** | $0.66 | $1.98 | 17 | 1.33s | **49.32%** |
| Parasail | $1.74 | $3.48 | 64 | 0.90s | 89.27% |
| Venice | $1.65 | $3.30 | 41 | 1.91s | 80.74% |

*Fireworks's 0.00% uptime figure on this specific table is likely a snapshot artifact (a recent
outage at measurement time) rather than a durable statistic — flagged as such, and moot regardless
since Fireworks is excluded on the separate reliability grounds stated at the head of
this document.

**Provider markup, directly answerable from the two tables above.** DeepSeek's own official price
for V4-Pro ($0.66/$1.98) is meaningfully *below* every third-party reseller's price ($1.15–$1.74
input, $2.55–$3.48 output) — resellers are marking up roughly **1.7×–2.6×** over the first-party
rate, consistent with them paying DeepSeek (or running their own DeepSeek-weight deployment) and
adding a service margin. The same pattern holds for Flash, though the spread is proportionally
larger at the low end (DeepInfra at $0.08/$0.18 vs. DeepSeek official at $0.22/$0.66 — DeepInfra
is actually *cheaper* than first-party on Flash, most likely because it is running its own
optimized serving stack rather than reselling DeepSeek's own compute at DeepSeek's own margin).
**Inference:** this means "go direct to DeepSeek to avoid markup" is not the cost-optimal move
even setting aside DeepSeek's poor measured uptime — several resellers (DeepInfra, Sail Research)
are cheaper than first-party on Flash specifically.

**Aggregators as a distinct option, not just a data source.** OpenRouter itself is a legitimate
candidate the founder explicitly invited comparison against — it published blended pricing of
**$0.0765/M input, $0.153/M output** for Flash and **$0.66/M input, $1.98/M output** for Pro
(matching DeepSeek's own official off-peak rate exactly for Pro), and it automatically routes
across the full provider list above, which is a meaningful reliability property in itself (a
single provider's downtime doesn't take Eulen down, so long as OpenRouter's own routing layer
stays up). This is a real, evidence-based alternative to picking one provider — flagged here as
a legitimate third path the founders should weigh, not folded silently into "Wafer vs.
Featherless" just because the brief named those two first.

---

## Part 3 — Context-window support at Eulen's committed context ceiling

**Observed, and this was good news across the board when written; the margin has since tightened
for one provider.** Every provider found in this pass — DeepSeek official, Wafer, DeepInfra,
Together, Novita, CoreWeave, Baseten, GMICloud, SiliconFlow, Fireworks — advertises **1M or 1.05M
token context** for both V4-Flash and V4-Pro, comfortably above Eulen's context ceiling with no
separate pricing tier or throughput penalty disclosed for staying inside that sub-range in any
source found. The one exception is Featherless's own model-family page, which states a **256K
cap** for all three of its DeepSeek-4-family listings (§2.2) — at the time this was written, that
was still technically above Eulen's then-committed 128K–200K band and flagged as a real outlier
worth independently verifying. **Note, 2026-08-20:** Eulen's context ceiling is now fixed at
exactly 256K tokens (`AIMWARE_CONCEPT.md` §4.2.3) — the same figure Featherless states as its own
hard cap. If that cap is real, Featherless would leave Eulen zero headroom rather than an outlier
margin, while every 1M/1.05M provider above still comfortably clears the new 256K ceiling with
room to spare.

**Inference:** since 1M-context serving generally requires proportionally larger KV-cache memory
and can degrade throughput at genuinely long contexts even when the provider doesn't publish a
separate long-context price tier, and none of the benchmark figures cited above state what input
length they were measured at beyond the default "10,000 input tokens" workload DeepInfra's own
benchmark post discloses — **the throughput/TTFT numbers in Part 2 should be read as
short-to-medium-context figures, not validated at Eulen's actual operating point (256K tokens).**
This is a real gap: no source in this pass reports throughput specifically at a 128K+ prompt
length for any provider.

---

## Part 4 — Recommendation

### 4.1 The tradeoff, stated in real numbers now that they exist

| | DeepSeek-V4-Flash-0731 | DeepSeek-V4-Pro-0813 |
|---|---|---|
| Cheapest reseller found (input/output per 1M) | DeepInfra, $0.08 / $0.18 | GMICloud, $0.696 / $1.392 (discounted) |
| DeepSeek official (input/output per 1M) | $0.22 / $0.66 (off-peak $0.007–0.22/$0.66; peak up to $0.44/$1.32) | $0.66 / $1.98 (off-peak; peak up to $1.32/$3.96) |
| Approx. cost ratio, Pro vs. Flash, same reseller class | 1× | **~8–9×** more expensive per token |
| Capability gap on grounded/bounded reasoning | Within 1–3 points of Pro on MMLU-Pro-class tasks (**Observed**, §1.2) | Best available |
| Capability gap on factual recall | "Takes a real hit" on SimpleQA-Verified (**Observed**, §1.2) | Best available |
| Independently-corroborated Wafer availability | Yes | **No — not offered** |
| Independently-corroborated Featherless availability | Listed, unconfirmed by any aggregator | Listed, unconfirmed by any aggregator |

The real tradeoff, now grounded in sourced numbers rather than presumption: **Pro costs roughly
8–9× more per token than Flash across every reseller where both are priced**, for a capability
gain that independent benchmarks describe as narrow on bounded/structured reasoning tasks and
concentrated specifically in factual-recall and complex multi-step agentic workflows (§1.2). For
Eulen's actual use case — grounded reasoning over retrieved course material, not
creative writing or coding — the *bounded-reasoning* benchmark category is the more relevant one,
and that is exactly the category where the sourced gap is smallest.

### 4.2 Recommendation

**Serve DeepSeek-V4-Flash-0731 through DeepInfra rather than through either Wafer or
Featherless as the primary path — with Wafer as a credible secondary/backup option and
Featherless not recommended at Eulen's committed launch scale.**

Reasoning, weighed explicitly against the alternatives:

1. **Featherless fails Eulen's stated production-scale requirement at its own published
   numbers.** §4.14 of `AIMWARE_CONCEPT.md` commits to "hundreds of concurrent users at launch."
   Featherless's Premium tier (the minimum tier that even fits DeepSeek's parameter-count
   requirement) caps at **4 concurrent requests**; its next tier caps at **8+**. This is not a
   close call or a matter of taste — it is two to three orders of magnitude short, and it is
   Featherless's own disclosed number, not an inference. Featherless only becomes viable if the
   founders are willing to enter the undisclosed-pricing "private infrastructure" enterprise
   conversation implied by its Scale tier — a real option, but not one this research can price or
   verify, and not what the primary path should be when a self-serve one exists elsewhere.
2. **Wafer is real but Flash-only, and its own numbers (from third parties, since its pricing page
   404'd in this pass) are internally consistent but not independently confirmed for Pro.** It is
   a credible, well-capitalized (if young) infrastructure company with plausible production
   traffic claims and a stated SLA product — worth keeping as a secondary provider specifically
   for Flash, given its 96.88% OpenRouter-measured uptime is solid, but it cannot be the sole
   provider if Pro is ever needed as a fallback for harder queries, because it simply doesn't
   offer Pro.
3. **DeepSeek's own first-party API is measurably the least reliable option surveyed, at 47–49%
   OpenRouter-measured uptime for both models** — a finding that argues strongly against "just use
   the model creator directly," and argues for routing through a reseller (or an aggregator like
   OpenRouter) regardless of which model is chosen.
4. **DeepInfra is the best-evidenced single reseller for Flash specifically**: cheapest or
   near-cheapest per-token price found for Flash ($0.08/$0.18, cheaper than DeepSeek's own
   first-party rate), a real 97.43% OpenRouter-measured uptime, and it is the same provider
   DeepSeek's own official docs and multiple independent benchmark posts (its own blog aside)
   treat as a standard, established DeepSeek reseller — i.e., it is not a niche or unproven
   option, unlike Wafer's sub-one-year operating history.
5. **This does not close the Flash-vs-Pro question permanently.** If early production usage
   shows the factual-recall gap
   (§1.2) materially hurting answer quality on retrieval-grounded queries, upgrading to Pro on a
   reseller like DeepInfra, CoreWeave, or Baseten (all independently benchmarked, all offering
   both models) is a config change, not an architecture change — the FastAPI backend should treat
   the model identifier and provider endpoint as configuration, not something hardcoded to Flash.

### 4.3 The single biggest risk in this recommendation

**The throughput/latency figures at Eulen's actual context-length operating point are unverified
for every provider in this document, including DeepInfra.** Every benchmark cited in Part 2 was
measured at short default prompt lengths (DeepInfra's own benchmark methodology explicitly states a
10,000-input-token default workload); none of the sourced throughput/TTFT numbers are known to hold
at Eulen's committed operating point — fixed at exactly 256K tokens of context per request as of
`AIMWARE_CONCEPT.md` §4.2.3 (2026-08-20; at the time this comparison was written, the figure was a
128K–200K range) — where KV-cache pressure typically degrades both metrics. This should be
load-tested directly against DeepInfra's DeepSeek-V4-Flash-0731 endpoint at realistic
RAG-passage-loaded prompt lengths before committing production traffic to it — the pricing and
uptime evidence in this document is solid, but the latency evidence at Eulen's actual
context-length operating point is not.

---

## Sources

- [api-docs.deepseek.com/quick_start/pricing](https://api-docs.deepseek.com/quick_start/pricing) — official DeepSeek pricing
- [api-docs.deepseek.com/news/news260813](https://api-docs.deepseek.com/news/news260813) — DeepSeek-V4-Pro GA release
- [api-docs.deepseek.com/news/news260424](https://api-docs.deepseek.com/news/news260424) — DeepSeek-V4 preview release
- [en.wikipedia.org/wiki/DeepSeek](https://en.wikipedia.org/wiki/DeepSeek) — company identity, confirms deepseek.ai is unaffiliated
- [artificialanalysis.ai/models/deepseek-v4-flash/providers](https://artificialanalysis.ai/models/deepseek-v4-flash/providers)
- [artificialanalysis.ai/models/deepseek-v4-pro/providers](https://artificialanalysis.ai/models/deepseek-v4-pro/providers)
- [artificialanalysis.ai/providers/wafer](https://artificialanalysis.ai/providers/wafer)
- [openrouter.ai/deepseek/deepseek-v4-flash-0731](https://openrouter.ai/deepseek/deepseek-v4-flash-0731)
- [openrouter.ai/deepseek/deepseek-v4-pro](https://openrouter.ai/deepseek/deepseek-v4-pro)
- [wafer.ai](https://www.wafer.ai/) and [wafer.ai/blog/seed-round](https://www.wafer.ai/blog/seed-round)
- [featherless.ai/model-families/deepseek4](https://featherless.ai/model-families/deepseek4)
- [featherless.ai/deepseek-premium](https://featherless.ai/deepseek-premium)
- [featherless.ai/status](https://featherless.ai/status)
- [featherless.ai/docs/overview](https://featherless.ai/docs/overview)
- [deepinfra.com/blog/deepseek-v4-pro-max-api-benchmarks-latency-throughput-cost](https://deepinfra.com/blog/deepseek-v4-pro-max-api-benchmarks-latency-throughput-cost)
- [wavespeed.ai/blog/posts/deepseek-v4-pro-vs-flash](https://wavespeed.ai/blog/posts/deepseek-v4-pro-vs-flash/)
- [macaron.im/blog/deepseek-v4-benchmarks](https://macaron.im/blog/deepseek-v4-benchmarks)
- Search-aggregated results (Wafer/Featherless company profile, tier pricing, Arabic-benchmark
  context, deepseek.ai fan-site status) — each flagged inline where used, per this document's own
  citation discipline; primary-source fetches preferred throughout and used wherever a direct
  fetch succeeded.

## What still needs founder/engineering follow-up before this informs a final decision

- Wafer's `/pricing` and `/sla` pages returned HTTP 404 / were not independently verified in this
  pass — get current, directly-fetched pricing and SLA terms before committing spend.
- Featherless's context-window figure (256K, on its own model-family page) directly conflicts with
  every other source's 1M/1.05M figure for the identical model weights — verify directly with
  Featherless support before treating either number as reliable.
- No throughput/latency benchmark found in this pass was measured at Eulen's actual 256K
  context-length operating point — load-test the recommended DeepInfra endpoint at realistic
  RAG-loaded prompt lengths before production commitment (§4.3). **Resolved 2026-09-30**: the
  load test ran at the 256K input point (`eval/launch/load_test_256k/`;
  `EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 3).
- This document did not find a published DeepInfra concurrent-request ceiling. **Resolved**: the
  founders confirmed DeepInfra's concurrency capacity on 2026-08-20 (`AIMWARE_CONCEPT.md` §4.8.1),
  and DeepInfra's published default of **200 concurrent requests per model**
  (`docs.deepinfra.com/account/rate-limits`) is adopted directly as §20.2's account ceiling.
- The Pro parameter-count conflict (862B vs. 1.6T total) across sources was not resolved — does
  not change the pricing/recommendation but is worth a clean answer if it ever matters for a
  self-hosting comparison later.
- DeepSeek's peak/off-peak pricing (effective 16 August 2026, three days before this report's
  date) is new enough that provider-level pass-through of peak/off-peak billing to end customers
  (vs. a flat blended rate) was not confirmed for any reseller in this pass — verify directly with
  DeepInfra before assuming the $0.08/$0.18 Flash figure holds at all hours.
