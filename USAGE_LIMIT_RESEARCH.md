# Usage-Limit Research — Eulen's Dual Rolling-Window Credit System

**Status:** The research behind Eulen's dual rolling-window credit system — the enforcement
algorithm, the calculation framework, and a first worked cost example. It does not carry the
shipped numbers: the per-tier credit values are set in `AIMWARE_CONCEPT.md` §4.8.1 and derived
in `EULEN_UNIT_ECONOMICS.md` §10. Every numeric value in Part 4 below is explicitly an
**illustrative worked example** demonstrating the method.

**A note on the cost basis used in Part 2.1 and Part 4.** The worked example prices a message by
amortizing a self-hosted RunPod A100 GPU pod. **Eulen does not self-host** — it serves through a
managed third-party provider (`AIMWARE_CONCEPT.md` §4.2.1), priced in
`INFERENCE_PROVIDER_COMPARISON.md`. The self-hosted model is kept here because it is the
comparison that established how much more expensive self-hosting would be — roughly 16× per
message (`EULEN_UNIT_ECONOMICS.md` §0) — which is the evidence the managed-provider arrangement
rests on. Read Part 2.1 and Part 4 as that comparison, not as Eulen's architecture.

**Method.** Sourced via `WebSearch`/`WebFetch` against official documentation, engineering
blogs, and pricing pages, plus this repository's own prior research
(`ACADEMIC_SOURCE_RESEARCH.md` Part 4, `docs/evaluations/competitors/ELICIT_RESEARCH.md`, `docs/evaluations/memory/MEMORY_EVAL_VLLM.md`,
`EULEN_COMPETITIVE_LANDSCAPE.md` and its six underlying `docs/evaluations/competitors/*_RESEARCH.md` reports). No live
interactive browser automation was used. Every claim is marked **Observed** (directly sourced,
cited) or **Inference** (this document's own reasoning connecting sourced facts to Eulen's
situation) — matching the citation discipline of `ACADEMIC_SOURCE_RESEARCH.md` and
`MEMORY_BEST_PRACTICES_RESEARCH.md`. No assumed number is ever presented as a verified fact;
every assumption in Part 4 is labeled **ASSUMED** inline, not just in a caveat paragraph.

**What stays out of scope, per the decision-tag discipline (`AIMWARE_CONCEPT.md` §1.3):** the
window structure (5h + 5d), the guiding calibration principle ("generous but not excessive"),
role-independence, hard-block-with-overage exhaustion behavior, the attachments+text/web-search
pool split, and queueing-for-saturation are all `[DECIDED]` and are treated as fixed constraints
throughout, never relitigated. What this document works on is the *enforcement algorithm* and
the *cost framework* the numeric values are derived through; the values themselves are set in
`AIMWARE_CONCEPT.md` §4.8.1.

---

## Part 1 — Enforcement algorithms for a dual rolling window

### 1.1 The five standard algorithms

**Fixed Window Counter.** A counter increments per request and resets at a fixed clock
boundary (e.g., every minute on the minute). **Observed** — Figma's own engineering blog
describes its failure mode precisely: a client can send the full quota "at 11:00:59" and the
full quota again "at 11:01:00 because a new counter begins at the start of each minute,"
doubling real throughput at the boundary
([figma.com/blog/an-alternative-approach-to-rate-limiting](https://www.figma.com/blog/an-alternative-approach-to-rate-limiting/)).
Memory cost is trivial (one integer per key); implementation is the simplest of the five; burst
behavior at window edges is its defining weakness.

**Sliding Window Log.** Every request timestamp is stored (e.g., in a sorted set), and a
request is counted by evicting timestamps older than the window and counting what remains.
**Observed** — this is exact (no approximation error) but memory-expensive: Figma's own
engineering post gives a concrete figure, "approximately 20 MB" of stored timestamps for their
use case at their scale, versus ~2.4 MB for their eventual alternative
([figma.com/blog/an-alternative-approach-to-rate-limiting](https://www.figma.com/blog/an-alternative-approach-to-rate-limiting/)).
Correct but the most expensive of the five per-key.

**Sliding Window Counter (weighted rolling average).** Stores only two integers per key — a
count for the current fixed sub-window and a count for the previous one — and estimates the
true rolling count via a weighted blend of the two, assuming uniform request distribution
within the previous window. **Observed, Cloudflare's own description of its production
algorithm:** *"only two numbers per counter"* are stored; the estimate uses the formula
`rate = previous_count × ((period_length − elapsed_time) / period_length) + current_count`
([blog.cloudflare.com — Counting things a lot of different things](https://blog.cloudflare.com/counting-things-a-lot-of-different-things/)).
**Observed — real production accuracy data:** tested across "400 million requests" from
"270,000 sources," Cloudflare found **0.003% of requests wrongly allowed or rate-limited**,
zero false positives (no legitimate traffic blocked), and only three false negatives across the
whole sample (same source). This is the algorithm most engineering write-ups converge on as
the practical default: **Observed**, a synthesized industry characterization from multiple
2026-dated engineering references states sliding window counter "pairs O(1) memory with
near-exact accuracy and a smoothed boundary"
([api7.ai/blog/rate-limiting-guide-algorithms-best-practices](https://api7.ai/blog/rate-limiting-guide-algorithms-best-practices);
corroborated by [digitalapplied.com — API Rate Limiting Strategies: 2026 Engineering
Reference](https://www.digitalapplied.com/blog/api-rate-limiting-strategies-2026-engineering-reference)).

**Figma's own variant, worth naming separately because it is a real, shipped hybrid.**
**Observed:** Figma explicitly rejected token bucket for their Redis-backed implementation
because *"its Redis operations aren't atomic. In a distributed environment, the 'read-and-
then-write' behavior creates a race condition, which means the rate limiter can at times be too
lenient."* They also rejected fixed window (boundary-doubling, above) and sliding window log
(memory cost, above). Their shipped design keeps **60 separate one-minute counters** in a Redis
hash for an hourly limit, incrementing the current minute's counter and summing all 60 on each
check — a hybrid of fixed-window counters at fine granularity and a sliding aggregation over
them. This trades a bounded, deliberate inaccuracy — **"variable leniency, up to 59 seconds"**
— for atomicity and ~90% less memory than the sliding log (2.4 MB vs. 20 MB, same source). Figma
states they chose to "sometimes be a tad harsher instead of slightly lenient"
([figma.com/blog](https://www.figma.com/blog/an-alternative-approach-to-rate-limiting/)).

**Token Bucket.** A bucket holds up to a maximum number of tokens; tokens drip in continuously
at a fixed rate; each request consumes one or more tokens; an empty bucket rejects the request.
**Observed — Stripe's own description of its production algorithm:** *"We use the token bucket
algorithm to do rate limiting"* — "a centralized bucket host where you take tokens on each
request, and slowly drip more tokens into the bucket. If the bucket is empty, reject the
request." Stripe explicitly engineers headroom for legitimate bursts: their request-rate
limiter is tuned to "briefly burst above the cap for sudden spikes in usage during real-time
events (e.g. a flash sale)" ([stripe.com/blog/rate-limiters](https://stripe.com/blog/rate-limiters)).
Continuous replenishment (not a stepped reset) is the defining property that distinguishes it
from every fixed/counter-based approach above — capacity regenerates smoothly over time rather
than snapping back to full at a boundary.

**Leaky Bucket.** The inverse framing of token bucket: requests fill a bucket of fixed capacity;
the bucket "leaks" (processes) requests at a constant rate regardless of arrival burstiness; an
overfull bucket rejects new requests. **Observed — Shopify's own description:** *"All Shopify
APIs use a leaky bucket algorithm to manage requests."* Their REST Admin API implementation:
"a standard bucket size of 40 requests and a leak rate enabling 2 requests per second," scaled
to "400 requests" bucket size for Shopify Plus merchants
([shopify.dev/docs/api/admin-rest/usage/rate-limits](https://shopify.dev/docs/api/admin-rest/usage/rate-limits);
corroborated by [shopify.com/partners/blog/graphql-rate-limits](https://www.shopify.com/partners/blog/graphql-rate-limits)).
**Observed — Shopify's GraphQL API uses a materially different, cost-weighted variant**: instead
of counting raw requests, each query is scored by structural complexity, and the bucket is
denominated in "points" (e.g., 50 points/second budget) rather than request count — directly
relevant to Eulen's own heterogeneous-cost problem (Part 3 below), since Shopify has already
solved "not every unit of traffic costs the same" inside a leaky-bucket frame
([shopify.com/partners/blog/graphql-rate-limits](https://www.shopify.com/partners/blog/graphql-rate-limits)).
Leaky bucket enforces a hard output *rate* (smoothing, no burst above the leak rate absorbed
into throughput); token bucket enforces a *ceiling* on burst size while still capping sustained
rate — the practical difference is whether bursts are treated as a feature (token bucket, burst
consumed from banked capacity) or a threat to be smoothed away entirely (leaky bucket).

**Formal/academic grounding.** Token bucket and leaky bucket both trace to formal traffic-
shaping specifications from telecom networking — the Generic Cell Rate Algorithm (GCRA), a
formally specified continuous-time equivalent of token bucket, standardized for ATM traffic
policing and widely cited as the rigorous version of the same idea implemented informally by
Stripe/GitHub/AWS above. This is **Inference** here only in that this document did not
independently re-derive the GCRA formalism from a primary telecom standards document — it is
well-established prior art referenced consistently across the practitioner sources cited in
this section, not a novel claim.

### 1.2 GitHub — a real-world example of layered limits, one raw-count and one weighted

**Observed.** GitHub enforces **two simultaneous tiers**: a **primary** rate limit (total
requests per hour) and a **secondary** rate limit (burst protection within shorter intervals,
triggered by concurrency above 100 requests, excessive same-endpoint calls per minute, or high
CPU cost per request) — exceeding either returns 403/429 with a `retry-after` header
([docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)).
**Observed — GitHub's GraphQL endpoint is explicitly cost-weighted, not request-counted:** *"no
more than 900 points per minute... for REST API endpoints, and no more than 2,000 points per
minute... for the GraphQL API endpoint"* — points, not raw request counts, are the unit being
rate-limited (same source; corroborated by
[lunar.dev — A Developer's Guide: Managing Rate Limits for the GitHub API](https://www.lunar.dev/post/a-developers-guide-managing-rate-limits-for-the-github-api)).
This is the same shape of problem Eulen has: **a raw request count is the wrong unit when
different requests cost wildly different amounts**, and GitHub's answer — assign each request a
point cost, rate-limit the point sum, not the request count — is a second, independent
precedent (after Shopify's GraphQL points) for exactly the heterogeneous-cost mechanism Part 3
proposes for Eulen's credit pool.

### 1.3 The specific problem: two simultaneous, differently-sized rolling windows

**This is well-precedented, not a novel problem.** Every major LLM API provider and API gateway
already runs multiple concurrently-enforced limit tiers over different time horizons, and the
pattern across all of them is identical: **most-restrictive-wins** — a request is only admitted
if it passes every active window's check simultaneously; whichever window is closest to
exhaustion determines the block.

**Observed — Anthropic's own Messages API**, fetched directly from its current rate-limits
documentation, enforces **three simultaneous per-model metrics** — requests per minute (RPM),
input tokens per minute (ITPM), output tokens per minute (OTPM) — using **the token bucket
algorithm**, stated explicitly: *"The API uses the token bucket algorithm to do rate limiting.
This means that your capacity is continuously replenished up to your maximum limit, rather than
being reset at fixed intervals"* ([platform.claude.com/docs/en/api/rate-limits](https://platform.claude.com/docs/en/api/rate-limits)).
Crucially, Anthropic's own docs describe exactly the most-restrictive-wins mechanism a dual-
window Eulen implementation needs: response headers report *"the values for the most
restrictive limit currently in effect"* — e.g., if an organization-level and a workspace-level
limit are both active, the returned headers reflect whichever one is closer to being exceeded
(same source). This is a **direct precedent for composing multiple simultaneous windows and
surfacing which one is binding**, from the exact reference class (Anthropic's own consumer/API
product) `AIMWARE_CONCEPT.md` §4.6 already cites for Eulen's overage-pattern design.

**Observed — OpenAI's API** enforces **RPM, RPD, TPM, and TPD simultaneously** (requests and
tokens, per-minute and per-day, four independent dimensions at once): *"Rate limits use metrics
such as RPM..., RPD..., TPM..., TPD..."* and *"Rate limits can be hit across any of the options
depending on what occurs first"*
([developers.openai.com/api/docs/guides/rate-limits](https://developers.openai.com/api/docs/guides/rate-limits)).
This is architecturally the closest existing precedent to Eulen's own 5h+5d shape — a *short*
window (per-minute) and a *long* window (per-day) enforced concurrently, first-to-threshold
blocks the request. OpenAI's public documentation does not disclose which algorithm implements
this (token bucket vs. counter) — flagged as a **gap**, not filled in by inference.

**Observed — AWS API Gateway** composes limit tiers explicitly by usage plan: a **per-second
token bucket** (`rateLimit`/`burstLimit`, i.e., "the rate in requests per second that tokens are
added to the token bucket, and... the capacity of the token bucket") stacked with a **separate
per-day quota** counter, both attached to the same usage plan, both must pass
([docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-request-throttling.html](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-request-throttling.html)).
**Observed — the composition order is hierarchical and cumulative**: request throttling is
applied at "per-client/per-method limits, per-method overall limits, account-level throttling,
and finally AWS Regional throttling" in sequence, and *"these limits can't be higher than the
AWS throttling limits"* one level up
([repost.aws — How API Gateway rate limiting works](https://repost.aws/questions/QUCYlmPsciQeKl-pyJoACobw/how-api-gateway-rate-limiting-works)).
This is the clearest published articulation found of **"most-restrictive-wins across a stack of
independently-enforced tiers"** as a named, deliberate architectural pattern, not an accident of
implementation.

### 1.4 Recommendation for Eulen's 5h/5d dual window

**Recommend: two independent token buckets per user, refilling continuously, most-restrictive-
wins.** Concretely: a 5-hour bucket with capacity equal to the 5h credit limit and a refill rate
of `capacity / 5h`, and a 5-day bucket with capacity equal to the 5d credit limit and a refill
rate of `capacity / 5d`, both keyed to the same user. A request's credit-weighted cost (Part 3)
is checked against *both* buckets before admission; the request is admitted only if both have
sufficient balance, and the cost is deducted from both on success (**Inference**, applying the
most-restrictive-wins pattern observed at Anthropic/OpenAI/AWS to Eulen's specific two-window
shape).

**Reasoning, weighed against the alternatives in §1.1–1.3:**

1. **Continuous replenishment matches the concept document's own language.** `AIMWARE_CONCEPT.md`
   §4.6 specifies "dual rolling windows," not "dual periodic resets." A fixed-window counter
   (even Figma's 60-bucket hybrid) approximates a rolling window but still has *some* boundary
   artifact; token bucket is the only one of the five with **zero boundary effect by
   construction** — capacity regenerates smoothly, second by second, with no reset instant at
   all. This is the same property Anthropic's own docs state explicitly as their reason for using
   it (§1.3, "continuously replenished... rather than being reset at fixed intervals").
2. **It natively supports variable-weight debits**, which Eulen's heterogeneous action costs
   require (Part 3). A token bucket already generalizes from "consume 1 token per request" to
   "consume N tokens per request" with no change to the underlying mechanism — this is exactly
   how Shopify's GraphQL points system and GitHub's points-per-request system already operate
   inside a bucket-shaped limiter (§1.1–1.2). A fixed-window or sliding-log counter would need
   the same generalization bolted on with no less complexity, and loses the continuous-
   replenishment property token bucket has for free.
3. **O(1) storage per user per window** — a token bucket needs only a current balance and a
   last-refill timestamp per (user, window) pair, i.e., two small numbers × 2 windows per user.
   This is materially cheaper than a sliding log (Figma's own 20 MB-vs-2.4 MB data point, §1.1)
   and comparable to a sliding window counter's two-integers-per-key footprint, without that
   algorithm's approximation error being introduced on top of an already-approximate "rolling
   window" concept.
4. **It is the exact mechanism the concept document's own cited reference class already uses.**
   `AIMWARE_CONCEPT.md` §4.6 explicitly models Eulen's exhaustion behavior on "Claude's own
   consumer/API overage pattern." Anthropic's Messages API — the literal API behind that
   reference — is confirmed, in its own current documentation, to run on token bucket (§1.3).
   Adopting the same algorithm for the same reference-class reason is not just technically sound,
   it is the most direct available precedent match to a decision Eulen has already made.
5. **Figma's rejection of token bucket does not apply to Eulen's likely implementation
   substrate.** Figma's stated objection (§1.1) was specifically about *non-atomic Redis
   read-then-write* in a naive implementation — a solvable implementation detail (Redis
   `EVAL`/Lua scripting, or an atomic `INCRBY`-based token-bucket variant, makes the check-and-
   deduct atomic) rather than an inherent flaw in the algorithm itself. Stripe, GitHub, and AWS
   all ship token bucket in production at Eulen-relevant or larger scale specifically because
   this is a solved problem, not an open one (§1.1, §1.3).

**What still needs deliberate design, not covered by algorithm choice alone:** the overage-
credit mechanism (`AIMWARE_CONCEPT.md` §4.6) is architecturally a **third, non-time-based
ledger** — a balance that is topped up by purchase, not by continuous refill, and drawn down
only after both rolling-window buckets are exhausted. This is a straightforward extension (check
order: 5h bucket → 5d bucket → overage ledger; deduct from the first that both has balance and
whose exhaustion doesn't itself trigger the hard block) but is a distinct data structure from the
two token buckets, not a third window of the same kind.

---

## Part 2 — How production AI products calibrate the numbers

### 2.1 Cost-based modeling

**Mechanism.** Estimate real infrastructure/API cost per unit of usage, then divide a target
cost ceiling (free tier) or a target-margin-adjusted revenue figure (paid tiers) by that
per-unit cost to back into a usage cap.

**Observed — GPU cost inputs, RunPod's own pricing page**, fetched directly
([runpod.io/pricing](https://www.runpod.io/pricing)):

| GPU | VRAM | Secure Cloud (pods, $/hr) | Serverless ($/hr active compute) |
|---|---|---|---|
| A100 PCIe | 80 GB | $1.39 | $2.72 |
| A100 SXM | 80 GB | $1.59 | — |
| H100 PCIe | 80 GB | $2.89 | $4.79 |
| H100 SXM | 80 GB | $3.29 | — |
| H100 NVL | 94 GB | $3.19 | — |
| H200 | 141 GB | $4.59 | $5.93 |
| L40S | 48 GB | $0.99 | $1.75 |

A100 80GB is the smallest GPU class with enough VRAM headroom to serve a ~27B-parameter model
plus a 128K–200K context window's KV cache at meaningful batch size without immediately forcing
aggressive quantization or multi-GPU tensor parallelism — consistent with
`docs/evaluations/memory/MEMORY_EVAL_VLLM.md` Part 3's finding that vLLM's tensor-parallelism and quantization
features are "directly applicable given the 128K–200K context commitment... unusually large and
KV-cache-memory-hungry at that model size." Serverless pricing runs 60–95% higher than dedicated
pods across every listed GPU class specifically because it prices in on-demand availability
rather than sustained utilization (**Inference**, reading the pricing differential); at "hundreds
of concurrent users" (`AIMWARE_CONCEPT.md` §4.14), dedicated/reserved capacity would be the more
realistic shape for a self-hosted deployment, so pod pricing (not serverless) is the more
representative input for this comparison at Eulen's committed scale.

**Observed — throughput data point.** A synthesized 2026 benchmark result reports **~577
tokens/second aggregate batched throughput for a 32B-class model (DeepSeek-R1-Distill-Qwen-32B)
on a single A100 80GB via vLLM**
([search-aggregated result citing vLLM/DeepSeek-R1-32B benchmarks](https://www.databasemart.com/blog/vllm-gpu-benchmark-a100-80gb);
corroborated in kind by
[markaicode.com/benchmarks/vllm-a100-benchmark](https://markaicode.com/benchmarks/vllm-a100-benchmark/)).
This figure is offered here as the best available public proxy for a ~27B dense model in a
self-hosted deployment — a hypothetical Eulen does not operate. It is not a benchmark of
anything Eulen runs, and it carries real uncertainty of its own: `docs/evaluations/memory/MEMORY_EVAL_VLLM.md`
Part 3 flags that "27B is not among the publicly documented stock Qwen3 release sizes." Treat it
as a comparison figure, not a budget input.

**Observed — real-world throughput discount.** An independent cost-modeling analysis states
plainly that published peak/batched throughput figures overstate real production throughput:
*"spiky, low-concurrency workloads underfill batches and run 3x to 5x worse than published peak
throughput"* and *"production duty cycle of 40% means real cost per 1M tokens is 2.5x the
formula output"*
([introl.com/blog/inference-unit-economics-true-cost-per-million-tokens-guide](https://introl.com/blog/inference-unit-economics-true-cost-per-million-tokens-guide)).
This is a real, sourced, general finding about the gap between benchmark and production
throughput — used in Part 4's worked example as the basis for a discount multiplier, applied as
an explicitly labeled assumption regarding its exact size for Eulen specifically.

**Observed — LLM API token pricing as an external reference point, not a cost input** (a
sanity-check ceiling for the self-hosted comparison, not Eulen's own cost). Anthropic's current published
per-million-token API rates: Claude Haiku 4.5 at $1/$5 (input/output), Sonnet 5 at $2/$10 (input/
output through an introductory period), Opus 5 at $5/$25
([search-aggregated result citing current Anthropic pricing](https://www.finout.io/blog/anthropic-api-pricing)).
**Inference:** the economic case for self-hosting rests on a self-hosted model's marginal cost
landing well under managed-API pricing by avoiding third-party margin. At Eulen's actual scale
it does not — `EULEN_UNIT_ECONOMICS.md` §0 finds a managed provider roughly 16× cheaper per
message than this self-hosted proxy, which is why Eulen serves through one. Directional sanity
check, not a number to design a limit against directly.

**Observed — the general self-hosted-cost formula**, stated plainly by an independent cost-
modeling source: `(GPU hourly cost) / (tokens/sec throughput × 3,600) × 1,000,000 = cost per
million tokens`
([gmicloud.ai/en/blog/llm-inference-cost-per-million-tokens](https://www.gmicloud.ai/en/blog/llm-inference-cost-per-million-tokens)).
This is the formula Part 4's worked example applies directly.

### 2.2 Usage-percentile-based sizing

**Mechanism.** Set the limit at a high percentile (commonly 95th or 99th) of the real or
expected usage distribution, so the cap binds only genuine outliers/power users, not typical
usage.

**Observed — the clearest documented real-world precedent for this exact methodology is 95th-
percentile bandwidth billing**, a decades-old, still-current telecom/hosting industry practice:
samples are taken at fixed intervals (e.g., every 5 minutes) over a billing period, sorted, and
the top 5% of samples are discarded — the value at the 95th-percentile mark is the billed/capped
figure, explicitly because it "allows a customer to have a short (less than 36 hours, given a
monthly billing period) burst in traffic without overage charges," insulating the metering
scheme from being distorted by brief spikes while still bounding sustained usage
([noction.com/blog/95th-percentile-explained](https://www.noction.com/blog/95th-percentile-explained);
[stackscale.com/blog/95-percentile-metering-billing-bandwidth](https://www.stackscale.com/blog/95-percentile-metering-billing-bandwidth/)).
**Observed — the same source notes 90th, 98th, and 99.9th percentiles are also used in
practice**, i.e., the exact percentile is a deliberate design choice trading strictness against
generosity, not a fixed standard.

**Observed — the applied version for API/SaaS rate-limit sizing** (distinct domain, same
statistical logic), synthesized from current 2026 API-gateway practitioner guidance: *"Run your
API for 2–4 weeks to collect p99 request rates per endpoint per user, then set your limit at
2–3× the observed p99... This gives legitimate power users headroom while still blocking abuse"*
([zuplo.com/learning-center/10-best-practices-for-api-rate-limiting-in-2026](https://zuplo.com/learning-center/10-best-practices-for-api-rate-limiting-in-2026);
corroborated in kind by
[api7.ai/learning-center/api-101/api-rate-limiting](https://api7.ai/learning-center/api-101/api-rate-limiting)).
The **multiplier-over-observed-p99** structure (not the raw p99 itself) is the actionable
pattern: measure real usage, find the percentile that separates typical from outlier usage, then
apply a generosity multiplier on top so the cap doesn't bind on the very users defining that
percentile.

**Direct implication and honest limitation for Eulen.** This methodology requires **real usage
data Eulen does not yet have** — it is fundamentally a post-launch calibration tool, not a
pre-launch one. **Inference:** the practical sequencing this suggests is to launch with
cost-based and competitor-benchmarked limits (§2.1, §2.3) as the initial numbers, instrument
real per-user usage from day one, and *replace* the initial numbers with percentile-based ones
once 2–4 weeks of real distribution data exists — exactly the cadence the Zuplo guidance above
describes, just applied to a product with no existing traffic yet rather than an established one.
This should be treated as a **launch-then-recalibrate** methodology, not a way to set day-one
numbers.

### 2.3 Competitor-benchmarked calibration

**Synthesizing the numeric figures already gathered in this repository's six competitor
reports** (`docs/evaluations/competitors/PERPLEXITY_RESEARCH.md`, `docs/evaluations/competitors/SCISPACE_RESEARCH.md`, `docs/evaluations/competitors/CONSENSUS_RESEARCH.md`,
`docs/evaluations/competitors/PAPERGUIDE_RESEARCH.md`, `docs/evaluations/competitors/ANARA_RESEARCH.md`, `docs/evaluations/competitors/ELICIT_RESEARCH.md`), all **Observed**
per those reports' own citation discipline, several flagged as internally conflicting across
sources within those same reports:

| Competitor | Free-tier headline limit | Paid-tier headline limit |
|---|---|---|
| **Perplexity** | Pro Search: ~3–5/day (sources conflict); Deep Research: 1/month vs. 5/day (sources strongly conflict) | Pro ($20/mo): Deep Research 20/day vs. 500/day (sources conflict) |
| **SciSpace** | 100 credits/month total; literature search reviews only top 5 papers/search | Premium ($12–20/mo): 1,200 credits/month |
| **Consensus** | Unlimited basic search; limited Pro messages/month (no fixed number disclosed); 3 Deep reviews/month; 10 Study Snapshots/month | Pro ($20/mo): unlimited Pro messages; 15 Deep reviews/month |
| **Paperguide** | 2,000 AI credits/month; 10 Search API requests/month | Plus ($17/mo): 12,500 credits/month, 100 API requests/month |
| **Anara** | "A daily usage limit" — ~2,000 AI words / 5 uploads per day (one source) vs. 10 uploads/600-page limit (another, likely stale) | Plus ($10–12/mo): "a weekly usage limit, much larger than Free's daily limit" (no fixed number disclosed) |
| **Elicit** | No numeric daily/monthly cap found — capacity limits expressed as feature-scope gates (paper counts, table columns, simultaneous-paper counts) rather than a unified quota | Pro ($49/mo): "Standard" Research Agent/Report/Review volume (undisclosed exact number) |

**Observed — the pattern EULEN_COMPETITIVE_LANDSCAPE.md already identified from these same six
reports, restated here because it is directly load-bearing for calibration, not just UX:**
*"no pre-task cost estimate, so a single expensive agentic task can silently consume an entire
month's allocation and hard-stop mid-task"* — SciSpace's "Agent is on a Coffee Break" cliff-edge
is named as "the single most repeated independent-reviewer criticism across this whole research
pass," and it lands hardest on exactly the price-sensitive student segment Eulen targets
(`EULEN_COMPETITIVE_LANDSCAPE.md`, "What to bring back to the founders").

**Applying "more generous than typical market limits, but not excessively so" literally.** The
concrete, comparable *unit* across these products is inconsistent (credits, papers, messages,
words) — no clean single number to multiply exists across all six. The two structurally
comparable data points are: (a) SciSpace's **100 credits/month** free-tier ceiling — a real,
fairly precisely disclosed number from the most directly-comparable competitor (an AI-native
research/study tool with a credit-pool free tier); and (b) Consensus's **unlimited-basic +
metered-synthesis** split, which is structurally the closest to Eulen's own attachments+text-
pool-vs-web-search-pool split. **Inference:** given the concept document's own generosity mandate
plus the competitive-landscape finding that *tightness*, not looseness, is this category's
dominant and most-complained-about failure mode, a defensible reading of "more generous, not
excessive" is a free-tier ceiling **meaningfully above** SciSpace's 100-credits/month floor —
e.g., in the 2–4× range — while still bounded well below what a paid tier receives, preserving
the free→paid gap that motivates upgrade. This is not a number Eulen should adopt uncritically;
it is the honest range this dataset supports, stated as a range because the underlying
competitor data itself (per every report's own caveats) is too inconsistent across sources to
support a single precise benchmark figure.

### 2.4 Reference precedent — Anthropic's and OpenAI's own consumer-product usage limits

This is the most directly relevant methodology, since `AIMWARE_CONCEPT.md` §4.6 explicitly
models Eulen's exhaustion behavior on this exact reference class.

**Observed — Claude.ai (Pro/Max), fetched directly from Anthropic's own support documentation.**
Claude.ai runs **two concurrent window types**: a **5-hour session window** ("Current session:
How much of your plan's five-hour session limit you've used thus far, plus the amount of time
remaining in the session") and a **weekly reset window**, tracked per-model for Opus specifically
and pooled for all other models
([support.claude.com/en/articles/9797557-usage-limit-best-practices](https://support.claude.com/en/articles/9797557-usage-limit-best-practices)).
**This 5-hour-session-plus-longer-window shape is the closest real-world precedent found for
Eulen's own dual-window structure** — Eulen's 5-day window is a different long-horizon choice
than Claude.ai's calendar-week reset, but the *dual-horizon* shape (a short session cap plus a
longer sustained-use cap) is the same pattern, from the exact product Eulen's own concept
document names as its reference. **Observed — numeric figures** (third-party-sourced, since
Anthropic's own page does not publish exact counts): Max plan tiers are commonly reported as "at
least 225 messages every 5 hours" (5× multiplier over Pro) and "at least 900 messages every 5
hours" (20× multiplier over Pro), with weekly caps scaling by the same 5×/20× multiplier
([krater.ai/blog/claude-usage-limits](https://krater.ai/blog/claude-usage-limits) — third-party,
not an Anthropic-published number, flagged accordingly). **Observed — Anthropic's own stated
variables affecting consumption per message:** "Message length, File attachment size, Current
conversation length, Tool usage (e.g., Research, web search), Model choice, Effort level,
Artifact creation and usage" — i.e., Anthropic already runs a de facto credit-weighted system
under a "messages" label, not a flat per-message counter, which directly corroborates Part 3's
premise that a single pool needs weighted debits (same source). **Observed — Anthropic's stated
philosophy for communicating limits leans on optimization, not restriction-justification**: the
support article frames managing limits around caching ("Content in projects is cached and
doesn't count against your limits when reused") rather than explaining or justifying the
underlying resource constraint to the user (same source) — a UX communication pattern, not a
calibration methodology, but directly relevant to how Eulen should *talk about* its own limits
once set.

**Observed — ChatGPT Plus/Pro**, third-party-sourced (OpenAI's own page was not directly
fetchable in this pass; treat these numbers as secondary): Plus ($20/mo) is commonly reported at
"160 messages per 3-hour rolling window" for the flagship model, with **per-model daily/weekly
sub-caps layered on top** (e.g., a reasoning-model variant capped separately at messages/day, a
lighter model capped at a higher daily count, a "Thinking" variant capped at messages/week)
([supermd.dev/chatgpt-message-limit](https://www.supermd.dev/chatgpt-message-limit); consistent
in shape with other 2026-dated aggregator sources found). This is architecturally notable: **a
rolling window (3 hours, explicitly described as "slots" that individually expire and recover
independently, not a single reset instant) is layered with *per-capability* sub-caps** — directly
analogous to Eulen's own text/attachment pool vs. separate web-search quota split
(`AIMWARE_CONCEPT.md` §4.6). **Observed, with an explicit caveat:** ChatGPT Pro ($200/mo) is
reported as removing the visible caps entirely, subject to an undisclosed fair-use provision —
i.e., even the most generous published consumer-AI tier in this reference class does not commit
to a literal unlimited number, only to hiding the mechanism from the user while still reserving
the right to throttle (same source). **Inference:** this is a data point against ever promising
Eulen users a literally uncapped tier, even at Escape — some enforceable ceiling (however high)
should exist even where it is not surfaced prominently in the UI, consistent with
`AIMWARE_CONCEPT.md` §4.6's "hard block... unless paid overage credits are available" already
implying no tier is genuinely unbounded.

**Verdict for this section.** Both reference products validate the dual-window shape itself
(short session + longer sustained window) as a real, shipped pattern, and both validate
weighted/variable consumption per action rather than flat per-message counting. Neither
publishes its internal cost model or the arithmetic behind its specific numbers — those figures
are commercially undisclosed at both companies, which is exactly why Part 4 below has to build
the calculation from first principles rather than reverse-engineering Anthropic's or OpenAI's
actual internal target numbers.

---

## Part 3 — A credit-weighting formula for heterogeneous action costs

### 3.1 How existing credit systems normalize heterogeneous cost

**Observed — OpenAI/Anthropic per-token API pricing is the purest real-world example of
cost-proportional metering**: the "credit" (a token) is priced identically regardless of what
the token is *for* — the heterogeneity is handled entirely by variable *quantity* (a long
response consumes more tokens than a short one) rather than variable *unit price* per action
type, with only coarse differentiation by model tier (Haiku vs. Sonnet vs. Opus pricing, §2.1).
This is the simplest possible normalization: one fungible unit, quantity varies, price per unit
is close to flat within a model.

**Observed — Zapier explicitly does NOT use a credit system**, and this is itself informative:
*"As of June 2026 Zapier had not moved to the credit or activity billing some competitors
adopted — it still uses task-based billing, not credits."* A "task" = one successfully-run action
step; *"Filters, Paths, Delays, and Formatter steps typically don't consume tasks"* — i.e.,
Zapier's normalization strategy is **binary inclusion/exclusion by step type**, not weighted
cost-per-type, and over-limit usage is simply billed at "roughly 1.25× the base task rate" rather
than metered by actual compute cost
([help.zapier.com/hc/en-us/articles/15279018245901](https://help.zapier.com/hc/en-us/articles/15279018245901-How-pay-per-task-billing-works-in-Zapier)).
**Inference:** this works for Zapier because its action steps have relatively bounded, similar
real costs (an API call to a SaaS integration) — it is a weaker precedent for Eulen, where the
cost spread between a short chat reply and a Council deliberation is enormous, not bounded.

**Observed — Notion AI's credit system is the closest precedent to Eulen's own stated problem**:
*"Credits are pooled across your workspace... Each custom agent run consumes credits based on
task complexity — longer instructions, more tool calls, and more database reads all push the
count higher"* — an explicitly **variable, complexity-scored** debit per action, priced at "$10
per 1,000" credits as the underlying real-money peg
([connex.digital/blog/notion-custom-agent-credits](https://connex.digital/blog/notion-custom-agent-credits-how-to-cut-costs-before-the-paid-era-begins/)).
Notably, Notion explicitly does **not** meter its lighter-weight AI features this way — *"Standard
AI Agents and Ask Notion stay included... at no extra charge"* — only the heaviest, most
open-ended capability (Custom Agents, analogous to Eulen's Council/Deep Research) is credit-
metered at all (same source). This is a real precedent for **tiering the metering mechanism
itself**, not just the numeric cap: cheap, bounded actions can be unmetered or flat-rate, while
expensive, open-ended actions get genuine per-instance cost scoring.

**Observed — Shopify's GraphQL query-cost model and GitHub's points-per-request model (§1.1,
1.2)** are the cleanest **pre-execution** cost-normalization precedents: a query/request is
scored for cost *before* being charged against the budget, using a declared or computed
complexity score, rather than metered *after* the fact by measuring actual resource consumption.
This maps directly onto what Eulen needs: a *known, declared* credit cost per action type
(reasoning temperature, deep research, Council, web search, attachment processing), not a
metered-after-the-fact billing reconciliation.

### 3.2 A proposed formula

```
credit_cost(action) = round( assumed_real_cost(action) / baseline_unit_cost )
```

where `baseline_unit_cost` is pegged to **one ordinary Low-reasoning chat message** (the
lowest-cost, highest-frequency action — mirroring how Notion pegs its dollar-denominated credit
unit and how Anthropic/OpenAI peg pricing to a token, the smallest fungible unit in their
systems), and `assumed_real_cost(action)` is the real infrastructure/API cost of the action, per
the Part 2.1 cost-modeling approach and the API pricing already sourced in
`ACADEMIC_SOURCE_RESEARCH.md` Part 4.

This directly generalizes the token-bucket mechanism from Part 1: instead of debiting "1" per
request, the bucket debits `credit_cost(action)`, which is exactly how Shopify's GraphQL points
system and GitHub's points-per-request system already operate inside a bucket-shaped limiter
(§1.1–1.2), and is exactly the generalization Part 1.4's recommendation already assumed.

### 3.3 Worked table — relative credit weights across Eulen's action types

Every row below states explicitly whether the underlying real-cost figure is **Observed**
(sourced, this document or prior repository research) or **ASSUMED** (this document's own
illustrative placeholder, pending Eulen's real internal figures). The final credit-weight column
is always **Inference/ASSUMED** — a ratio computed from the row's cost estimate, never a sourced
fact on its own.

| Action | Real-cost basis | Cost estimate | Basis label | Credit weight (illustrative) |
|---|---|---|---|---|
| **Low-reasoning chat message** | Self-hosted RunPod A100 inference; ~1,500 total tokens (ASSUMED token count) at the throughput/cost model in Part 4.1 | ≈ $0.003/message | **ASSUMED** token count; **Observed** GPU price/throughput inputs (Part 2.1, Part 4.1) | **1** (baseline, by definition) |
| **Medium-reasoning chat message** | Same inference substrate; longer deliberation/output — ASSUMED 2.5× the token volume of Low | ≈ $0.0075/message | **ASSUMED** multiplier | **2.5** |
| **High-reasoning chat message** | Same substrate; extended reasoning trace + longer answer — ASSUMED 6× the token volume of Low | ≈ $0.018/message | **ASSUMED** multiplier | **6** |
| **Web search call** | Tavily Search ($7/1,000 requests, **Observed**, `ACADEMIC_SOURCE_RESEARCH.md` §4.2 via [exa.ai/pricing](https://exa.ai/pricing)) or Brave Search ($5/1,000 requests, **Observed**, same doc §4.2 via [brave.com/search/api](https://brave.com/search/api/)) | ≈ $0.005–0.007/call | **Observed** API pricing; **ASSUMED** which provider Eulen picks | **~2** *(drawn from the separate web-search quota, per `AIMWARE_CONCEPT.md` §4.6 — not the same pool as the rows above; shown here only for cross-comparison of real cost magnitude)* |
| **Attachment processing (avg. document)** | Firecrawl `/parse`-equivalent extraction at 1 credit/page (**Observed**, `ACADEMIC_SOURCE_RESEARCH.md` §4.1b, Firecrawl Hobby tier $16/mo ÷ 5,000 credits = $0.0032/credit); ASSUMED average attachment = 5 pages | ≈ $0.016/attachment | **Observed** per-page cost; **ASSUMED** average page count | **~5** |
| **Deep Research (Elicit-backed) call** | No public per-call Elicit API price exists — Elicit's API is bundled into flat monthly seat pricing ($49/mo Pro, **Observed**, `docs/evaluations/competitors/ELICIT_RESEARCH.md` §10), not metered per-call. ASSUMED: amortize a Pro seat over an ASSUMED 100 Deep-Research-triggering calls/month | ≈ $0.49/call | **ASSUMED** entirely — Elicit discloses no per-call cost; this is a placeholder pending real usage-volume data | **~165** |
| **Council deliberation (Escape-exclusive)** | ASSUMED: 4 sub-agents each run at High-reasoning-equivalent cost, plus one synthesis pass at High-reasoning-equivalent cost | ≈ 5 × $0.018 = $0.09/deliberation | **ASSUMED** agent count and per-agent cost | **~30** |

**What this table is and is not.** It demonstrates the *mechanism* — real or best-available cost
inputs converted to a common unit via division by a pegged baseline — with every non-sourced
number flagged inline. The Deep Research and Council rows in particular rest on real assumptions
about call volume and agent count that Eulen does not yet have real data for; they are included
specifically because the brief asks for a worked table across *all* named action types, not
because these two rows carry the same evidentiary weight as the chat-message and web-search
rows. Before this table informs a real credit schedule, the Elicit call-volume assumption and the
Council agent-count assumption both need real founder-supplied figures.

---

## Part 4 — Synthesis: recommended methodology and a fully worked illustrative example

### 4.1 Recommended enforcement algorithm

**Two independent, continuously-refilling token buckets per user — one sized to the 5-hour
window, one sized to the 5-day window — checked and debited together on every request
(most-restrictive-wins), plus a third, non-time-based overage ledger drawn down only after both
buckets are exhausted.** Full reasoning in Part 1.4. This is directly precedented at Anthropic
(the concept document's own named reference class), OpenAI, AWS API Gateway, and Stripe, and it
is the only one of the five general algorithms that natively supports both continuous
(non-stepped) replenishment and variable-weight debits without bolting either property on
separately.

### 4.2 Recommended calibration methodology

**A staged combination, not a single method, matched to what Eulen actually has at each stage:**

1. **At launch, before real usage data exists:** cost-based modeling (Part 2.1) sets the *floor*
   — the minimum viable ceiling that keeps free-tier COGS bounded and paid-tier gross margin
   sane — and competitor-benchmarked calibration (Part 2.3) sets the *generosity target* above
   that floor, per the concept document's own explicit "more generous than typical, not
   excessively so" instruction. Anthropic's and OpenAI's own dual-window shape (Part 2.4) informs
   the *structure* (a short burst window layered under a longer sustained-use window, both
   variable-weighted per action) independent of the specific numbers.
2. **Post-launch, once 2–4 weeks of real usage data exists:** percentile-based sizing (Part 2.2)
   *replaces* the launch numbers — measure real p95/p99 per-user consumption inside each window,
   and set the operating limit at a multiplier over that observed percentile, exactly as the
   Zuplo methodology describes. This is the only genuinely data-grounded method of the three, and
   it is unavailable until Eulen has users.

This sequencing is itself the recommendation: **do not treat the launch numbers as final.** They
should be explicitly documented as provisional, cost-and-competitor-derived estimates with a
committed recalibration point at a stated usage-data threshold (e.g., "revisit after the first
30 days of production traffic, or 1,000 active users, whichever comes first" — a concrete trigger
Eulen's own team should set, not asserted here).

### 4.3 Fully worked illustrative example

**Every number in this section is illustrative and explicitly flagged. None of it is a
recommendation to ship these exact figures — it demonstrates how the method runs, so the
founders can substitute Aimware's real internal cost and budget figures into the same
calculation.**

**Step 1 — per-message inference cost (Inference, computed from Observed inputs + one ASSUMED
discount factor).**

- GPU: RunPod A100 80GB PCIe, Secure Cloud pod, **$1.39/hr** (**Observed**, Part 2.1).
- Peak batched throughput proxy: **~577 tokens/sec** for a 32B-class model on this GPU
  (**Observed**, Part 2.1 — a proxy for Eulen's ~27B model, not a benchmark of Eulen's actual
  checkpoint).
- Real-world duty-cycle discount: **ASSUMED 3×** underutilization penalty versus peak batched
  throughput, within the "3x to 5x worse than published peak throughput" range an independent
  cost-modeling source states for spiky, low-concurrency production workloads (**Observed** range,
  Part 2.1; **ASSUMED** where within that range Eulen would actually land).
- Effective throughput: 577 ÷ 3 ≈ **192 tokens/sec**.
- Cost per token: $1.39 / (192 × 3,600) ≈ **$0.00000201/token** (≈ $2.01 per million tokens).
- ASSUMED baseline Low-reasoning message size: **1,500 total tokens** (800 input + 700 output —
  **ASSUMED**, no Eulen-specific traffic data exists yet).
- **Baseline message cost ≈ $0.003.**

**Step 2 — assumed target cost ceilings / margins (ASSUMED throughout — placeholders pending
Aimware's real budget figures).**

| Tier | Assumed target | Assumed monthly COGS ceiling |
|---|---|---|
| Idle (free) | Flat COGS ceiling — ASSUMED **$1.00/user/month** | $1.00 |
| Mach ($10/mo) | ASSUMED **75% target gross margin** | $10 × 0.25 = $2.50 |
| Escape ($30/mo) | ASSUMED **80% target gross margin** | $30 × 0.20 = $6.00 |

**Step 3 — convert to a monthly credit budget** (credit ≡ $0.003, the Part 3.3 baseline peg):

| Tier | Monthly COGS ceiling | Monthly credit budget |
|---|---|---|
| Idle | $1.00 | 1.00 / 0.003 ≈ **333 credits** |
| Mach | $2.50 | 2.50 / 0.003 ≈ **833 credits** |
| Escape | $6.00 | 6.00 / 0.003 ≈ **2,000 credits** |

This yields tier multipliers of **~2.5× (Mach vs. Idle)** and **~6× (Escape vs. Idle)** —
satisfying `AIMWARE_CONCEPT.md` §4.6's "usage-window multiplier that scales up per tier"
requirement, with the multiplier derived from assumed margin targets rather than picked
arbitrarily.

**Step 4 — split the monthly budget across the 5h/5d dual window** (Inference, applying the
Part 1.4 algorithm and the SciSpace "Coffee Break" lesson from `EULEN_COMPETITIVE_LANDSCAPE.md`
that a single sitting must never be able to exhaust the whole multi-day pool):

A 30-day month contains six non-overlapping 5-day periods. ASSUME the 5-day window carries
**1/6th of the monthly budget** (a rolling window, not six discrete resets, but a reasonable
sizing anchor), and the 5-hour window carries **~45% of the 5-day window's credits** — generous
enough for one genuinely long study session, bounded well short of letting one sitting exhaust
the multi-day pool:

| Tier | 5-day window (credits) | 5-hour window (credits) |
|---|---|---|
| Idle | 333 ÷ 6 ≈ **55** | 55 × 0.45 ≈ **25** |
| Mach | 833 ÷ 6 ≈ **139** → **140** | 140 × 0.45 ≈ **63** → **65** |
| Escape | 2,000 ÷ 6 ≈ **333** | 333 × 0.45 ≈ **150** |

**Step 5 — reading these numbers back into real actions**, using the Part 3.3 credit weights,
for concreteness (illustrative — not a claim about what a real user session should look like):
at Idle's 25-credit 5-hour window, a student could send **25 Low-reasoning messages**, or
**~10 Medium-reasoning messages**, or a mix — but could not trigger even a single Deep Research
call (≈165 credits) within a whole 5-day window (55 credits) at this illustrative sizing, which
would itself be a signal — if this is the real intended behavior — that Deep Research should be
gated off Idle entirely (consistent with the competitive pattern found across Elicit/Consensus/
SciSpace of reserving the heaviest capability for paid tiers, `EULEN_COMPETITIVE_LANDSCAPE.md`
"Where they genuinely differ"), or a signal that either the Deep Research credit weight or the
Idle budget assumption needs revisiting once real figures replace the ASSUMED inputs above.

### 4.4 The ASSUMED inputs this worked example rests on

Every one of the following is an ASSUMED input in §4.3, named so the worked example is not
mistaken for a shipped figure. The shipped figures, and what has since been done about each of
these, are in `EULEN_UNIT_ECONOMICS.md`:

- Real average token volume per Low/Medium/High-reasoning message (ASSUMED 1,500 / 3,750 /
  9,000 tokens) — tested against real comparable-product data in
  `COMPARABLE_USAGE_BENCHMARKS.md` and found generous rather than thin.
- Real target free-tier COGS ceiling and real target paid-tier gross margins (ASSUMED
  $1.00 flat / 75% / 80%) — still assumptions.
- Throughput for the self-hosted comparison, currently a 32B-model proxy figure plus an ASSUMED
  3× duty-cycle discount. No dedicated benchmarking is owed here: Eulen does not self-host, so
  this only ever bounds the comparison, not a production budget.
- Real expected Deep Research and Council call volume per active user, replacing the ASSUMED
  100-calls/month Elicit amortization and the ASSUMED 4-agent Council cost model — still
  assumptions.
- The 5-day-window-to-monthly-budget split and the 5-hour-to-5-day ratio, ASSUMED 1/6th and 45%
  here purely to demonstrate the method. The shipped split is solved for a 3.25× 5-day:5-hour
  ratio against real benchmarks (`EULEN_UNIT_ECONOMICS.md` §10.3).

---

## Sources

- `ACADEMIC_SOURCE_RESEARCH.md` Part 4 (this repository) — Firecrawl, Brave, Tavily, Exa, SerpApi
  pricing
- `docs/evaluations/competitors/ELICIT_RESEARCH.md` (this repository) — Elicit pricing/plan structure
- `docs/evaluations/memory/MEMORY_EVAL_VLLM.md` (this repository) — vLLM/RunPod production-serving fit for a ~27B model
- `EULEN_COMPETITIVE_LANDSCAPE.md` and `docs/evaluations/competitors/PERPLEXITY_RESEARCH.md`, `docs/evaluations/competitors/SCISPACE_RESEARCH.md`,
  `docs/evaluations/competitors/CONSENSUS_RESEARCH.md`, `docs/evaluations/competitors/PAPERGUIDE_RESEARCH.md`, `docs/evaluations/competitors/ANARA_RESEARCH.md` (this
  repository) — competitor limit numbers
- [stripe.com/blog/rate-limiters](https://stripe.com/blog/rate-limiters)
- [blog.cloudflare.com/counting-things-a-lot-of-different-things](https://blog.cloudflare.com/counting-things-a-lot-of-different-things/)
- [figma.com/blog/an-alternative-approach-to-rate-limiting](https://www.figma.com/blog/an-alternative-approach-to-rate-limiting/)
- [shopify.dev/docs/api/admin-rest/usage/rate-limits](https://shopify.dev/docs/api/admin-rest/usage/rate-limits)
- [shopify.com/partners/blog/graphql-rate-limits](https://www.shopify.com/partners/blog/graphql-rate-limits)
- [docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
- [platform.claude.com/docs/en/api/rate-limits](https://platform.claude.com/docs/en/api/rate-limits)
- [developers.openai.com/api/docs/guides/rate-limits](https://developers.openai.com/api/docs/guides/rate-limits)
- [docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-request-throttling.html](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-request-throttling.html)
- [support.claude.com/en/articles/9797557-usage-limit-best-practices](https://support.claude.com/en/articles/9797557-usage-limit-best-practices)
- [supermd.dev/chatgpt-message-limit](https://www.supermd.dev/chatgpt-message-limit)
- [runpod.io/pricing](https://www.runpod.io/pricing)
- [databasemart.com/blog/vllm-gpu-benchmark-a100-80gb](https://www.databasemart.com/blog/vllm-gpu-benchmark-a100-80gb)
- [introl.com/blog/inference-unit-economics-true-cost-per-million-tokens-guide](https://introl.com/blog/inference-unit-economics-true-cost-per-million-tokens-guide)
- [gmicloud.ai/en/blog/llm-inference-cost-per-million-tokens](https://www.gmicloud.ai/en/blog/llm-inference-cost-per-million-tokens)
- [finout.io/blog/anthropic-api-pricing](https://www.finout.io/blog/anthropic-api-pricing)
- [noction.com/blog/95th-percentile-explained](https://www.noction.com/blog/95th-percentile-explained)
- [stackscale.com/blog/95-percentile-metering-billing-bandwidth](https://www.stackscale.com/blog/95-percentile-metering-billing-bandwidth/)
- [zuplo.com/learning-center/10-best-practices-for-api-rate-limiting-in-2026](https://zuplo.com/learning-center/10-best-practices-for-api-rate-limiting-in-2026)
- [help.zapier.com/hc/en-us/articles/15279018245901](https://help.zapier.com/hc/en-us/articles/15279018245901-How-pay-per-task-billing-works-in-Zapier)
- [connex.digital/blog/notion-custom-agent-credits](https://connex.digital/blog/notion-custom-agent-credits-how-to-cut-costs-before-the-paid-era-begins/)
