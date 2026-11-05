# Usage-Forecasting Methodology — Estimating Eulen's Usage Distribution Before Launch

**Status:** The pre-launch usage-distribution methodology behind Eulen's credit sizing —
specifically the sub-problem `USAGE_LIMIT_RESEARCH.md` Part 2.2 identified but explicitly
declined to solve: *"this methodology requires real usage data Eulen does not yet have... it is
fundamentally a post-launch calibration tool, not a pre-launch one."* This document is that
pre-launch problem, worked from first principles. It does not carry the shipped numbers (those
are in `AIMWARE_CONCEPT.md` §4.8.1, derived in `EULEN_UNIT_ECONOMICS.md` §10) — it builds the
evidence base and the method those numbers were produced by, and the method Eulen's real
figures get substituted into once they exist.

**Method.** Sourced via `WebSearch`/`WebFetch` against engineering blogs, published research
(NBER, arXiv), official company research pages, and industry practitioner writing. No live
interactive browser automation was used — a parallel research pass covers inference-provider
pricing separately. Every claim is marked **Observed** (directly sourced, cited) or **Inference**
(this document's own reasoning connecting sourced facts to Eulen's situation) — matching the
citation discipline of `USAGE_LIMIT_RESEARCH.md` and `ACADEMIC_SOURCE_RESEARCH.md`. Several
sub-questions in the brief turned up **no good public data** — this is stated plainly where it
occurs, rather than stretched from a weak source. A handful of sources were geo-blocked at fetch
time (US-only radio-station syndication mirrors); where that happened, the underlying figures were
still recoverable verbatim from the search index and are cited with that caveat noted inline.

**Relationship to `USAGE_LIMIT_RESEARCH.md`.** That document's Part 1 (enforcement algorithm —
dual token buckets) and Part 3 (credit-weighting formula) are unaffected by anything here and are
treated as settled inputs. Its Part 2.2 (percentile-based sizing) and Part 4 (worked example) are
extended, not replaced: this document supplies the missing pre-launch input — a *reasoned initial
distribution assumption* — that Part 4's worked example currently has to skip by going straight to
cost-based and competitor-based floors. This document also does not relitigate
`AIMWARE_CONCEPT.md`'s `[DECIDED]` items (dual rolling windows, hard-block-with-overage,
role-independence), and it does not itself assert any numeric credit value — it produces the
distribution assumption those values are sized against.

---

## Part 1 — The general shape of usage distribution in freemium/SaaS/AI products

### 1.1 The consistent finding: heavily right-skewed, not normal, not uniform

**Observed — the foundational heuristic is the "90-9-1" participation-inequality rule**, decades
old in web-community research: of any population interacting with a platform, roughly 90% are
passive/light users, 9% are moderate, and 1% drive a disproportionate share of activity
([hivebrite.io/glossary/90-9-1-rule](https://hivebrite.io/glossary/90-9-1-rule/)). **Observed —
the same source family frames this explicitly as a power-law/Zipf shape**, not a bell curve: *"a
tiny elite... produce two-thirds of all edits"* is the kind of ratio this heuristic predicts, and
recent commentary notes the top segment is itself internally skewed the same way ("the 1% itself
isn't flat") — a power law nested inside a power law
([wbcomdesigns.com/power-user-curve-online-community](https://wbcomdesigns.com/power-user-curve-online-community)).

**Observed — the most rigorously sourced single data point found in this research pass**, from a
UX-research analysis built specifically around rejecting "design for the average user" as a
methodology, citing named-platform data for each figure: P95-to-P50 usage ratios vary by product
category but are never close to 1:1 —

| Category | P95:P50 ratio (Observed) |
|---|---|
| E-commerce sessions | 3–5× |
| Enterprise SaaS | 6–17× |
| Social-media task completion | 70× |
| Social-network building actions | 550× |
| Mobile-gaming revenue | 100×+ |

— with concrete named-platform examples cited directly: **Wikipedia**, *"99.8% of visitors are
lurkers... a tiny elite of 0.003% (just 1,000 people) produce two-thirds of all edits"*; **X**,
*"the median user posts 2 times a month, while the 90th percentile posts 138 times, a 69× gap"*;
**TikTok**, *"the top 1% of creators produce 147× more videos than light posters"*; and, closest to
Eulen's own product shape, **enterprise coding-assistant usage**, where *"P95 developers"* generate
*"17× more requests to AI assistants"* than P50 users
([uxtigers.com/post/p50-vs-p95](https://www.uxtigers.com/post/p50-vs-p95)). The article's central
thesis — *"digital behavior... follows skewed distributions, where large populations of casual
users coexist with a small group of intensely active ones"* — is stated as the general rule, not
an exception, across every product category it examines (same source).

**Observed — Anthropic's own Economic Index corroborates concentration, though along different
axes than per-user message count.** The top 10 conversation-task types fell from 24% to 19% of all
Claude.ai traffic between two measurement points (a *decrease* in concentration, but still nearly a
fifth of all traffic in ten task categories out of a much larger space), and the top 20 countries
account for 48% of all per-capita usage
([anthropic.com/research/economic-index-june-2026-report](https://www.anthropic.com/research/economic-index-june-2026-report)).
This is concentration by task-type and geography, not directly a per-user distribution — flagged
as a **related but distinct axis of skew**, not double-counted as the same finding as the P50/P95
data above.

**Observed — an independent framing from AI infrastructure economics (a16z) generalizes this to
query/input diversity rather than pure volume**: *"the majority of work will be in the tail —
where the value per query is relatively low,"* and the article documents that in search-query
distributions, *"the top keywords account for less than 30% of all terms — the remaining 70%...
lie in the tail."* It further argues this tail concentration can produce **diseconomies of scale**
for AI products specifically — *"developers may need 10x more data to achieve a 2x subjective
improvement"* on tail cases
([a16z.com/taming-the-tail-adventures-in-improving-ai-economics](https://a16z.com/taming-the-tail-adventures-in-improving-ai-economics/)).
**Inference:** this is a distinct phenomenon from *volume* skew (Part 1's main finding) — it is
about the diversity/rarity of what users ask, not how often a given user asks — but the two
compound for Eulen: a small set of users drives most *volume*, and even accounting for that, the
*content* those heavy users generate is itself long-tailed and harder to serve cheaply at scale.

**Inference, flagged explicitly as unsourced by its own author.** A frequently-surfacing
AI-SaaS-pricing blog post asserts *"the top 20% of users consume 80% of your compute"* and *"the
top 1–2% can account for 40–50% of total inference costs"* with a fully worked numeric example
(80% of users at 5–10 queries/day, 18% at 50/day, 2% at 300–500/day) — but on direct inspection,
**no source or dataset is cited for these specific ratios; they are presented as the author's own
illustrative framework**, not measured data
([tianpan.co/blog/2026-04-17-pricing-ai-features-unit-economics](https://tianpan.co/blog/2026-04-17-pricing-ai-features-unit-economics)).
It is included here only because its *shape* (an 80/20-into-98/2 nested split) is directionally
consistent with every sourced data point above, and because it is a commonly-repeated mental model
in AI-SaaS pricing discussion — but it must not be cited as if it were measured fact.

### 1.2 What this establishes for Eulen

**Inference.** Every sourced data point in §1.1 — from community-engagement research, a
cross-category UX analysis, and Anthropic's own product telemetry — agrees on the same qualitative
shape: **usage in consumer/prosumer digital products is heavy-tailed (power-law-like), not normal
and not uniform, and the P95:P50 ratio is typically in the high single digits to double digits for
SaaS/enterprise-tool-shaped products** (the "Enterprise SaaS: 6–17×" row is the closest sourced
category-analog to Eulen's shape — a subscription productivity tool with per-action cost, not a
pure social platform). Assuming anything close to a normal distribution for Eulen's own per-user
usage — the natural naive assumption absent other information — would be a **methodological
error the sourced evidence directly contradicts**. Part 7 makes this the first concrete input to
Eulen's initial distribution assumption.

---

## Part 2 — Pre-launch usage forecasting methods

### 2.1 Analogous-product benchmarking

**Observed — this is the standard, named methodology in demand-forecasting practice for products
without their own history**: *"using analogues is one of the most effective techniques for
building an artificial history — finding patterns in similar products and using them as a
reference to shape an initial demand curve"*
([prediko.io/forecasting-demand-planning/demand-forecasting-new-products](https://www.prediko.io/forecasting-demand-planning/demand-forecasting-new-products)).
The same source names the **Bass diffusion model** as a standard companion technique specifically
built for new-product forecasting — it models adoption as a curve (not a step function), calibrated
using coefficients typically borrowed from comparable prior product launches, since a genuinely new
product has no coefficients of its own to fit.

**Inference — direct application to Eulen.** `USAGE_LIMIT_RESEARCH.md` Part 2.3 already gathered
Eulen's own comparable-set (Perplexity, SciSpace, Consensus, Paperguide, Anara, Elicit) for
*limit-number* benchmarking; the same comparable set is the correct analog source for *usage-shape*
benchmarking too — but as documented there, none of those six competitor reports disclose anything
close to a real per-user usage distribution (messages/day, session frequency), only headline
plan-limit numbers. **This is a genuine gap**, not one this document can close: the analogous-product
method is the right method, but the specific analog data it requires (real competitor usage
distributions) is not publicly disclosed by any of Eulen's direct competitors. The best available
analog data is therefore one level removed — general-purpose AI chatbot usage patterns (Part 3),
not study-tool-specific ones.

### 2.2 Capacity planning without historical precedent — the "test to a multiple of last known load" pattern

**Observed — Shopify's own engineering account of preparing infrastructure components that had no
prior peak-season data point** (a rebuilt analytics platform deployed after the previous Black
Friday): rather than extrapolating from a history that didn't exist for that specific system, they
*"ran targeted Game Days to map performance under simulated holiday stress"* — deliberately
injecting *"increased traffic loads,"* *"database latency,"* and *"cache failures"* to observe
breaking points directly, rather than projecting a curve
([blog.bytebytego.com/p/how-shopify-prepares-for-black-friday](https://blog.bytebytego.com/p/how-shopify-prepares-for-black-friday)).
**Observed — where Shopify does have a prior-year baseline**, their scale tests deliberately target
a **multiple of last year's observed load, not last year's load itself**: *"Scale Tests 3–5 targeted
150% of last year's load,"* with p99 stress scenarios tested even further beyond that (same source).
**This is the general pattern this section's research converges on: where real precedent exists, test
to a deliberate multiple of it; where no precedent exists, simulate stress directly and observe the
breaking point, rather than inventing a number.**

**Observed — a general e-commerce capacity-planning heuristic for translating last year's peak into
this year's target, when at least *some* prior data exists**: *"look at last year's analytics to
identify the busiest 5-minute windows, estimate this year's marketing reach, and derive a rough
multiplier like 'We expect 3x last year'"*
([dev.to/ravikantshukla — Scaling for Surges: How E-commerce Giants Handle Black Friday](https://dev.to/ravikantshukla/scaling-for-surges-how-e-commerce-giants-handle-black-friday-big-billion-day-traffic-32o4)).
**Inference.** Eulen has no "last year" at all, so this specific heuristic isn't directly
applicable at launch — but it establishes the pattern Part 5 extends: seasonal/event capacity
planning in practice is built around applying a stress multiplier to *some* baseline, and the
multiplier itself, not the baseline, is where the judgment call lives.

### 2.3 The API/rate-limit-specific version of "no historical data yet"

**Observed — the dominant practitioner guidance for launching a *new* metered API surface (not a
new company, but a new limited resource on an existing one) is explicitly iterative, not
predictive**: *"enable rate limits with a high initial value to start collecting rate limit data...
observe actual usage patterns without prematurely blocking legitimate traffic,"* then *"adjust
limits based on observed usage"*
([getknit.dev/blog/10-best-practices-for-api-rate-limiting-and-throttling](https://www.getknit.dev/blog/10-best-practices-for-api-rate-limiting-and-throttling));
a complementary pattern is to **dark-launch** the limiter — *"put rate limiters behind feature
flags... dark launch each rate limiter to watch the traffic they would block and evaluate if it is
the correct decision"* before actually enforcing it
([gravitee.io/blog/rate-limiting-apis-scale-patterns-strategies](https://www.gravitee.io/blog/rate-limiting-apis-scale-patterns-strategies)).

**Observed — a more structured version of the same idea, specific to budgeting a limit before any
traffic exists**, describes a qualitative (not formula-driven) workflow: map high-value customer
workflows and ask *"how many [actions] can a customer reasonably [take] in ten minutes without
contacting support?"* rather than defaulting to a generic number; classify traffic as
*"human-paced, automation-paced, or background-sync-paced"*; and build **three separate budgets by
time horizon** — a *burst* budget, a *sustained* budget, and a *recovery* budget (headroom after
retries/outages) — before launch, then validate each against simulated normal load, simulated heavy
legitimate load, and simulated degraded/recovery load
([momentslog.com/development/api-rate-limit-budget-checklist](https://www.momentslog.com/development/api-rate-limit-budget-checklist-how-to-prevent-customer-facing-throttling-before-launch)).
This source is explicit that it offers **no formula or benchmark number** — *"avoid pretending
there is a universal number... exact values depend on architecture and business context"* (same
source) — it is a structured way to reason about the problem, not a number-generating method.

**Direct tension with Eulen's own design, flagged explicitly.** The "start high, tighten later"
pattern (§2.3, first paragraph) is standard for rate limits whose failure mode is *false-positive
blocking of legitimate traffic* — the cost of guessing too generously is a delayed tightening cycle,
not solvency risk. **Inference.** Eulen's dual-window credit system is different in kind: because
enforcement is a *hard block with real per-credit inference cost behind it* (not a
request-count throttle with near-zero marginal cost per allowed request), "start generous and
tighten later" directly trades away cost-ceiling protection for UX generosity — the two goals this
document's brief identifies as in tension are exactly what this pattern would optimize one of at
the expense of the other. This is why Part 2.1–2.2's *simulate-and-bound* pattern (Shopify's Game
Days, deliberate stress multipliers) is the better-fitted precedent for Eulen than §2.3's
"start high" pattern — Eulen needs the cost ceiling to be right on day one, not discovered by
observing how much money leaked out before the first correction.

### 2.4 Cohort/beta-program-based modeling — an honest gap

**This sub-question turned up materially weaker sourcing than the others**, and that should be
stated plainly rather than dressed up. The search results returned mostly SaaS-marketing-content
sites (`fastercapital.com`, `editorialge.com`, `ustechautomations.com`) whose "statistics" — e.g., a
claimed *"2.4x more actionable feedback"* from behaviorally-segmented beta cohorts, or a claimed
*"40% power users / 40% moderate / 20% low-engagement"* typical beta-cohort split — carry **no
visible source, dataset, or methodology description** on inspection, and read as generic
content-marketing assertions rather than research findings. **This document does not cite those
numbers as fact.** What can be said with confidence, as a matter of general practice rather than a
specific sourced statistic, is: **Inference** — a beta/pilot cohort, if Eulen runs one before
general availability, is the *only* pre-launch method in this whole document that would produce
*actual Eulen-specific usage data* rather than an analogy or an assumption, which makes it
methodologically stronger than every other technique in this Part 2 *if* Aimware has the ability to
run one. Whether a beta cohort is planned is outside this document's scope to assume — flagged as a
question for the founders, not resolved here. **Note, 2026-10-04:** `EULEN_BACKEND_IMPLEMENTATION_PLAN.md`
§0.2 records that the product has **no closed beta phase** — that is about feature gating, not about a
go-to-market pilot cohort — so this stays a founder question about go-to-market rather than an
engineering one, and the model rests on comparable benchmarks until a cohort exists.

### 2.5 Formal capacity-planning grounding for the aggregate case: queueing theory

**Observed.** Modern capacity-planning practice for concurrent-load systems still traces to
**Erlang's early-20th-century telecom traffic formulas**, developed originally *"to plan
infrastructure requirements for the Danish telephone system"*
([javacodegeeks.com — Sizing Thread Pools with Century-Old Telecom Math](https://www.javacodegeeks.com/2026/08/sizing-thread-pools-with-century-old-telecom-math-erlangs-loss-and-delay-formulas.html)).
**Observed — the two named formulas address structurally different failure modes**: **Erlang B**
models a *loss system* — a request arriving when all capacity is occupied is rejected outright
(directly analogous to Eulen's hard-block-on-exhaustion design); **Erlang C** models a *delay
system* — a blocked request queues instead of being rejected, and *"as worker utilization creeps
closer to 100%, queue wait times explode exponentially"*
([metricgate.com/blogs/capacity-planning-erlang-b-c](https://metricgate.com/blogs/capacity-planning-erlang-b-c/)).
**Inference — direct relevance to Eulen.** Eulen's own token-bucket hard-block (per
`USAGE_LIMIT_RESEARCH.md` Part 1.4) is architecturally an Erlang-B-shaped system at the per-user
credit level (exhaustion = rejection, not queueing) — but the concept document's own **queueing-
for-saturation requirement** (`AIMWARE_CONCEPT.md` §4.7, "saturation is absorbed by a queueing
mechanism, never by hard-failing requests") makes the *aggregate infrastructure* layer
Erlang-C-shaped instead: individual users get a hard per-credit ceiling, but the shared GPU
capacity behind all of them together is meant to queue, not reject, when many users are
simultaneously active. **This distinction — a loss system at the per-user economic layer, a delay
system at the shared-infrastructure layer — is exactly the seam Part 6 needs to model the aggregate
worst case correctly**, and it is a real, formally-grounded distinction, not an invented one.

---

## Part 3 — Published usage statistics from comparable products

### 3.1 General-purpose AI chatbot usage — strong, primary-sourced data exists

**Observed — the most rigorous public source found is the NBER working paper co-authored by
OpenAI's own economic research team**, based on a *"privacy-preserving automated classification"*
of roughly 1.1–1.5 million ChatGPT conversations, covering November 2022 through July 2025
([nber.org/papers/w34255](https://www.nber.org/papers/w34255); PDF at
[nber.org/system/files/working_papers/w34255/w34255.pdf](https://www.nber.org/system/files/working_papers/w34255/w34255.pdf)).
**Observed — scale and growth**: by July 2025, ChatGPT reached **~700 million weekly active users**
sending **18 billion messages per week**, roughly **29,000 messages/second** in aggregate; daily
message volume grew from 451 million (June 2024) to 2.63 billion (June 2025)
([openai.com/index/how-people-are-using-chatgpt](https://openai.com/index/how-people-are-using-chatgpt/);
corroborated in the NBER paper itself). **Inference, arithmetic from these two Observed figures**:
18 billion messages ÷ 700 million weekly active users ≈ **25.7 messages per active user per week**,
i.e., roughly **3.7 messages/user/day** as a population-wide *average* — explicitly an average, not
a distribution; per Part 1, the real distribution behind this average is almost certainly heavily
right-skewed, so this number describes the *mean*, not what a typical or a heavy user actually
sends.

**Observed — usage-category breakdown**, from the same paper: roughly **49% "Asking"**
(information retrieval/guidance), **40% "Doing"** (writing, coding, analysis), and **11%
"Expressing"** (creative/conversational); **~75%** of conversations fall into "Practical Guidance,"
"Seeking Information," and "Writing" combined; **non-work usage grew from 53% to over 70%** of all
messages between late 2022 and mid-2025 (same source).

**Observed, with an explicit reliability caveat.** A secondary aggregator source (not NBER- or
OpenAI-published, and its own underlying methodology is not disclosed) reports: average **23
minutes/day** total ChatGPT usage across sessions, average **7.4-minute** session length, **34% of
users** report sessions under 10 minutes, and — the one figure with direct relevance to Eulen's
study-assistant framing — **"students spend 27% more time per session than working professionals,"**
attributed to *"extended writing and research tasks"*
([zebracat.ai/post/chatgpt-usage-statistics](https://www.zebracat.ai/post/chatgpt-usage-statistics)).
**This entire paragraph is flagged as secondary-sourced and lower-confidence than the NBER-derived
figures above** — consistent with how `USAGE_LIMIT_RESEARCH.md` §2.4 flagged the krater.ai
Claude-usage-limit figures as third-party, not first-party. It should not be weighted the same as
the NBER paper's own numbers in any downstream calculation.

**Observed — Anthropic's own product telemetry adds time-pattern data, a different axis than
ChatGPT's volume data**: personal (non-work) Claude.ai conversations run **~35% of traffic on
weekdays, rising to nearly 50% on weekends**; usage shows clear diurnal rhythms (*"news requests
peak at 7 a.m. local time... recipe queries are 2.3 times more frequent at 6 p.m."*); and sharp
calendar-linked spikes exist for specific task types — *"tax-related requests were eight times as
common"* on the US tax deadline versus an average day in the same month
([anthropic.com/research/economic-index-june-2026-report](https://www.anthropic.com/research/economic-index-june-2026-report)).
**Inference.** This last data point — an 8× single-day spike tied to a hard calendar deadline for a
*specific task category* — is the closest sourced analog found anywhere in this research pass to
what an exam-deadline spike in Eulen-specific usage might look like: not a smooth seasonal
curve, but a sharp, deadline-anchored multiplier on a narrow task type. Part 5 builds on this
directly.

### 3.2 Academic/study-tool-specific usage — a genuine, stated gap

**This is the sub-question where the honest answer is "no good public data exists,"** and it should
be said as directly as the brief asked for. Search passes specifically targeting Quizlet, Course
Hero, and Chegg usage-frequency data (sessions/day, messages/session, DAU/MAU ratios — anything
structurally comparable to the NBER ChatGPT figures above) returned **no primary usage-distribution
data from any of the three** — only high-level traffic-trend commentary (e.g., **Observed**, "Chegg
non-subscriber traffic declined 49% year-over-year in January 2025," a business-health signal, not
a usage-shape one) and marketing copy about product scope. **None of these companies publish
anything resembling the NBER paper's message-volume or session-length rigor.** This is a real,
stated gap, not a weak source being stretched to look authoritative.

**Observed — the one directly relevant, credibly-sourced data point found is about *timing*, not
*volume*, and comes from Quizlet's own analysis of Google Trends search data (distributed via
Stacker) across four academic years (2022–2025)**: in the UK, GCSE-exam-prep search queries
*"climbed between 128% and 141% in the 30 days before peaking,"* a pattern the researchers
themselves describe as *"calm, calm, calm, panic"* — and this shape recurs consistently across all
four measured years, which the study's authors use to argue it reflects a *"stable feature of how
students approach exam season"* rather than a one-off or pandemic-era anomaly
(reported via [Stacker-syndicated coverage, e.g. lascrucesbulletin.com](https://www.lascrucesbulletin.com/premium/stacker/stories/when-panic-hits-new-data-maps-the-moment-students-start-studying,169203)
and [wsbtv.com](https://www.wsbtv.com/news/when-panic-hits-new/HSBZE633LY7S3L2TDRMLF2WJPU/)).
**Verification caveat, stated plainly**: every syndicated mirror of this article this research pass
attempted to fetch directly returned either a US-only geo-block or an HTTP 403 — the figures above
were recovered from the search-index summary of the article's own quoted text, not from a directly
rendered page. The quote itself (*"climbed between 128% and 141%... calm, calm, calm, panic"*) is
specific and distinctive enough that it is very unlikely to be a search-summarization artifact
rather than the source's actual wording, but this document flags the verification gap rather than
silently treating it as equivalent to a directly-fetched primary source.

**Observed, but explicitly unsourced by its own author — a widely-repeated but unverifiable
figure.** An early search pass returned a claim that "Quizlet reports a 28% traffic spike and 35%
increase in engagement during exam season." **This document could not independently verify this
figure against any Quizlet-published source, press release, or the Stacker study above** — repeated
targeted searches for it turned up nothing, and it does not appear in the Stacker/Google-Trends
study that *is* independently verifiable (§3.2, previous paragraph). **This figure is not included
as a citable fact in this document** and should not be relied upon; it is named here only so it is
not silently rediscovered and mistaken for verified in a future pass.

**Observed — a related but distinct data point, from network/infrastructure literature rather than
product-usage literature**: university IT/network-planning sources describe exam-period demand in
capacity terms rather than product-engagement terms — *"seasonal peaks during midterms/finals...
can double or triple normal loads"* and *"network spikes during finals week are predictable and can
be prepared for"*
([key2optics.com/campus-internet-bandwidth-how-much-do-you-really-need](https://key2optics.com/campus-internet-bandwidth-how-much-do-you-really-need/)).
**This specific "double or triple" figure carries no cited source or methodology in the article
itself** — flagged as a directional, unsourced assertion, not a measured statistic, the same caveat
class as the tianpan.co figures in Part 1. It is included because it is directionally consistent
with the Quizlet Google Trends finding and the Anthropic tax-deadline spike finding above (a real,
sourced, multi-times spike around a hard calendar deadline), even though its own specific magnitude
is not independently verifiable.

### 3.3 Synthesis for Part 3

**Inference.** Two things can be said with real confidence from sourced data, and one honest gap
must be stated: (1) general-purpose AI-chatbot usage is well-measured (NBER/OpenAI) and shows a
population mean of roughly 3–4 messages/user/day, dominated by short, practical-guidance-shaped
interactions; (2) exam-adjacent study behavior shows a real, multi-year-consistent, sharp
pre-deadline surge — order-of-magnitude "climbs to well over double the baseline in the 30 days
before an exam," corroborated in shape (though not in exact magnitude) by both the Quizlet/Google
Trends study and the unrelated campus-network literature; and (3) **no company in Eulen's own
direct competitive set, and no independent researcher found in this pass, publishes a real
per-user usage distribution for an academic AI study tool specifically** — the NBER-quality data
that exists for general chatbots simply does not exist for this product category. Eulen's initial
distribution assumption therefore has to be built by combining general-chatbot volume data with
academic-calendar-specific *timing* data, because no single source provides both at once.

---

## Part 4 — Choosing the percentile-to-limit multiplier: how the number itself gets picked

`USAGE_LIMIT_RESEARCH.md` §2.2 already established the pattern (*"set the limit at 2–3× the
observed p99"*) and the closest real precedent (95th-percentile bandwidth billing). This section
goes one level deeper, into **what determines whether the multiplier should be 2×, 3×, or
something else** — the brief's explicit ask.

### 4.1 The multiplier is a deliberately chosen trade, not a fixed constant

**Observed — the 95th-percentile billing precedent itself uses a range of percentiles in practice,
not one fixed value**: *"90th, 98th, and 99.9th percentiles are also used"* alongside the
conventional 95th, explicitly *"a deliberate design choice trading strictness against generosity,
not a fixed standard"* (`USAGE_LIMIT_RESEARCH.md` §2.2, citing
[noction.com/blog/95th-percentile-explained](https://www.noction.com/blog/95th-percentile-explained)).
The *percentile chosen* and the *multiplier applied on top of it* are two separate knobs on the same
underlying trade-off, and both move in the same direction: a higher percentile (99.9th vs. 95th) or
a larger multiplier (3× vs. 2×) both push the limit further from "typical" and closer to
"never binds except on genuine outliers."

**Observed — a directly transferable framing from mechanical/structural engineering, where "factor
of safety" is the multiplier's literal namesake concept**: *"typical factors of safety used in
product design are between 2 and 2.5 for common applications,"* while *"critical components require
at least a factor of four... non-critical components generally have a factor of two"*
([firgelliauto.com/blogs/engineering-calculators/factor-of-safety-calculator](https://www.firgelliauto.com/blogs/engineering-calculators/factor-of-safety-calculator)).
**Inference — what actually drives that number up or down in every domain surveyed in this
research pass (billing percentile choice, structural engineering, API rate limiting) is the same
underlying trade-off, just phrased differently by domain:**

- **What does binding the limit cost you, if it binds on a legitimate user?** In structural
  engineering, under-building risks catastrophic failure and loss of life — hence the 4× minimum
  for critical components. In a billing/rate-limit context, binding too tight on a legitimate user
  costs churn, support load, or (per `EULEN_COMPETITIVE_LANDSCAPE.md`'s "Coffee Break" finding
  already surfaced in `USAGE_LIMIT_RESEARCH.md` §2.3) reputational damage in a category where
  *tightness*, not generosity, is the dominant competitor complaint.
- **What does not binding the limit cost you, if it never binds on the actual outlier it exists to
  catch?** In billing, an over-generous percentile/multiplier means genuine abuse or runaway cost
  goes unchecked. In structural engineering, an oversized safety factor is pure cost — material,
  weight, money — with no offsetting benefit once the real failure mode is covered.
- **How confident are you in the underlying percentile estimate itself?** A multiplier is not just
  "generosity" — it is also a hedge against *measurement uncertainty* in the percentile it's applied
  to. The API rate-limiting guidance in `USAGE_LIMIT_RESEARCH.md` §2.2 (Zuplo) recommends **2–4
  weeks of real data** before trusting a measured p99 at all; a wider multiplier compensates for a
  percentile estimated on less data or a less stable population.

### 4.2 Direct application: Eulen's multiplier choice needs to be asymmetric by *reason for exceeding*, not a single number

**Inference.** Eulen's specific situation sharpens this trade-off in a way the generic guidance
doesn't address, because of one fact `USAGE_LIMIT_RESEARCH.md` already established: **the hard-block
design means the limit is not a fraud/abuse backstop the way an API rate limit usually is — it is
the actual mechanism by which Eulen bounds its own COGS.** This changes which side of the trade-off
should dominate the choice, relative to the generic advice above:

- A **too-tight** limit for Eulen costs exactly what `EULEN_COMPETITIVE_LANDSCAPE.md` already
  identified as the single most-repeated competitor complaint in this whole research program (per
  `USAGE_LIMIT_RESEARCH.md` §2.3) — a cliff-edge mid-task cutoff, in a price-sensitive student
  segment.
- A **too-loose** limit for Eulen costs real, metered inference dollars per credit, directly and
  proportionally — not the diffuse "some abuse gets through" cost a rate limiter normally guards
  against. Because Eulen's action costs are heterogeneous (`USAGE_LIMIT_RESEARCH.md` Part 3), a
  too-loose limit's downside is not bounded the way a flat-cost API request's downside is — a
  generous multiplier applied to a distribution that includes Deep Research/Council calls (≈165×
  and ≈30× the baseline credit weight, per that document's Part 3.3) means the "generosity" is
  itself heterogeneous in dollar terms, not just in credit terms.

**This is why this document's own Part 6 below treats the aggregate/concurrent case, not the
percentile-multiplier choice alone, as the more load-bearing lever for Eulen's actual solvency
risk** — the multiplier bounds any *one* user's worst case by construction (the token-bucket
ceiling), so its main effect is on UX generosity and typical-user satisfaction, not on catastrophic
tail cost. The catastrophic tail cost question is a different, aggregate one, addressed directly in
Part 6.

---

## Part 5 — Bursty/seasonal capacity planning for an academic-calendar product

### 5.1 Documented practice for known cyclical demand does exist — just not from EdTech specifically

**Observed — the single most directly comparable real-world precedent found in this entire research
pass is Intuit's TurboTax tax-season engineering.** Like Eulen, TurboTax has **calendar-anchored,
predictable, extreme demand concentration** rather than steady-state traffic: *"each year, TurboTax
sees peak usage in the months of January... April... and October,"* with April 15 alone producing
*"185 billion real-time transactions... 11 million transactions per second"* and *"500 million user
requests"*
([Riverbed case study PDF](https://www.riverbed.com/riverbed-wp-content/uploads/2023/02/0133_RVBD_Intuit_CS_US_032715_Web.pdf);
corroborated by
[medium.com/intuit-engineering — TurboTax moves to Kubernetes](https://medium.com/intuit-engineering/turbotax-moves-to-kubernetes-an-intuit-journey-part-1-aa861c061a11)).
**Observed — Intuit's methodology response was infrastructural elasticity plus dedicated
observability tooling for the peak window specifically**, not a static year-round capacity
allocation: a cloud migration specifically to enable that elasticity, and *"troubleshooting time...
dropped by more than 80%"* via purpose-built peak-season monitoring (Riverbed source, same
citation). **Inference.** This is the clearest available precedent for the general principle Eulen's
own capacity model should adopt: **a hard-calendar-deadline-driven product does not average its
peak into its steady-state provisioning — it treats the peak window as a distinct operating regime
with its own tooling and elasticity plan**, and Eulen's exam-period demand (however its exact
magnitude gets estimated) should be planned the same way, not smoothed into an annual average.

**Observed — Shopify's Black Friday methodology (already cited in Part 2.2) is the second-closest
precedent, differing from TurboTax in one relevant way**: Shopify's peak is externally-caused
(retailer promotional activity) rather than internally-predictable-by-calendar the way both
TurboTax's and Eulen's are — but the response pattern (test to a deliberate multiple of known load,
p99 stress test beyond that, Game-Day simulation where no direct precedent exists) is directly
reusable regardless of *why* the peak occurs.

**Observed — the university network-infrastructure literature (§3.2) independently corroborates
that exam-period demand is treated as a distinct planning regime in practice**, not folded into
average provisioning: *"good planning means provisioning for these peaks, not just average daily
use"* and *"network spikes during finals week are predictable and can be prepared for"*
(key2optics.com, cited in §3.2) — the specific multiplier claimed there ("double or triple") is
unsourced, as already flagged, but the planning *principle* — provision for the peak window as its
own case — is stated independently by both this source and the TurboTax/Shopify precedents, which
is a meaningfully more reliable form of corroboration than any one of the three sources alone.

### 5.2 What is and isn't transferable to Eulen specifically

**Inference.** Two structural differences from all three precedents above matter for how directly
they transfer:

1. **TurboTax's and Shopify's peaks are single, sharp calendar/event dates (April 15, the Friday
   after Thanksgiving); Eulen's is a *window*, not a date** — a multi-week exam period per academic
   institution, and per `AIMWARE_CONCEPT.md` §4.3, Eulen serves students across *multiple*
   universities and majors simultaneously via its silo/index architecture. **This means Eulen's
   aggregate peak is a superposition of many institutions' exam calendars, not one shared deadline**
   — a real complicating factor neither TurboTax (one shared national tax deadline) nor Shopify (one
   shared shopping event) has to model. Depending on how concentrated Eulen's early user base is by
   institution (a fact this document cannot know pre-launch), the aggregate peak could be either
   smoothed out (many staggered exam periods) or sharply concentrated (a launch cohort drawn heavily
   from a small number of partner universities with synchronized calendars) — this is a real
   uncertainty, not resolved by any source found in this pass, and should be treated as an explicit
   open input in Part 7's synthesis rather than assumed away.
2. **The Quizlet/Google-Trends finding (§3.2) — a *search-behavior* proxy for study intensity — is
   the best available *timing* analog specifically because it is measured at the individual-student
   level across many institutions and two full countries, rather than at a single organization's
   traffic level the way TurboTax/Shopify data is.** Its "128–141% climb over 30 days, four
   consecutive years" shape is a more directly transferable *timing curve* for Eulen's exam-period
   ramp than either the TurboTax or Shopify precedent, even though it measures search queries, not
   AI-assistant usage.

---

## Part 6 — Worst-case cost: per-user (trivial, bounded) vs. aggregate/concurrent (the real risk)

This is the section that directly answers the brief's framing question: given Eulen's hard-block
design already bounds any single user's per-window cost by construction, does that per-user number
matter for solvency risk, or does the aggregate case dominate — and how should the aggregate case be
modeled?

### 6.1 Per-user worst case is real but bounded, and — this document's own assessment — not the
binding constraint

**Inference, restating the brief's own premise because it is correct and load-bearing.** Per
`USAGE_LIMIT_RESEARCH.md` Part 1.4, Eulen's token-bucket design means a single user's maximum
possible cost in any window is exactly `(5h bucket capacity + 5d bucket capacity) × real cost per
credit`, a closed-form, fully known number the instant the credit values and cost-per-credit are
set. **This is qualitatively different from an uncapped or purely rate-limited system** — there is
no scenario, however adversarial, in which one user's cost exceeds this figure, short of a bug in
the enforcement mechanism itself (a correctness/security concern, not a forecasting one, and out of
this document's scope). **This number is useful for setting per-tier COGS ceilings (exactly what
`USAGE_LIMIT_RESEARCH.md` Part 4.3's Step 2–3 already does) but it is not, on its own, a statement
about solvency risk** — solvency risk is a function of *how many users simultaneously approach that
ceiling at once*, which is an aggregate question the per-user bound says nothing about.

### 6.2 The aggregate/concurrent case is structurally a capacity-planning problem, not a unit-economics problem

**Observed — this is precisely the distinction the SaaS-as-insurance-product framework makes
explicit**: individual customer cost is modeled as *"a heterogeneous loss distribution — some
customers generate minimal costs while others create extreme tail events,"* but the methodology the
paper develops for the *portfolio*-level worst case is explicitly actuarial, not per-customer:
*"characterizing individual customer cost distributions, modeling dependency structures between
customers, [and] computing portfolio tail metrics (Value-at-Risk, expected shortfall)"*
([arxiv.org/pdf/2605.16699 — Your SaaS Is an Insurance Product](https://arxiv.org/pdf/2605.16699)).
**Observed — the paper's own central insight is that this changes with scale via the law of large
numbers**: *"larger customer bases enable better prediction through the law of large numbers,
reducing per-unit risk exposure"* (same source) — i.e., the *relative* danger of aggregate tail risk
shrinks as the user base grows, **but Eulen at launch is explicitly the opposite case: a small,
early user base, which is exactly where this framework says aggregate tail risk is *least* smoothed
out and *most* dangerous.**

**Inference — the specific mechanism that makes "dependency structure between customers" the
crux for Eulen.** The insurance-portfolio framing above is only benign if customer cost events are
*independent* — the reason large insurance pools work is that one customer's claim doesn't make
another's more likely. **Eulen's academic-calendar-driven usage pattern (Part 5) is the opposite of
independent: exam periods are, by construction, the mechanism by which many users' heavy-usage
windows become correlated with each other.** This is the single most important reframing this
document can offer: **Eulen's worst-case aggregate cost question is not "what if unusually many
users independently roll high usage in the same 5-hour window" (a law-of-large-numbers-friendly,
smoothing scenario) — it is "what if a correlated subset of the user base, sharing an exam calendar,
simultaneously approaches their per-window ceiling because the same event is driving all of them at
once"** (a genuinely correlated, non-smoothing scenario, structurally the same shape as an
insurance portfolio with geographically-correlated catastrophe risk, not a diversified
i.i.d. portfolio).

### 6.3 The correct modeling tool for the correlated aggregate case: queueing theory over the shared substrate, not per-user statistics

**Inference, connecting Part 2.5's Erlang framing directly to this question.** Because the per-user
ceiling is already a fixed, known number (§6.1), the aggregate worst-case cost question reduces to:
**"in the worst realistic scenario, how many users are simultaneously active and near their
per-window ceiling at once, and does the underlying infrastructure — not the credit ledger, the
actual GPU capacity — have queueing (not cost-overrun) as its failure mode at that concurrency?"**
This is precisely the Erlang-C-shaped question identified in Part 2.5: `AIMWARE_CONCEPT.md` §4.7
already commits to queueing, not hard-failing, as the response to infrastructure saturation. **The
aggregate worst case is therefore correctly modeled as a queueing-capacity problem (how much GPU
capacity is needed so that exam-week concurrent demand queues briefly rather than fails, and what
does that capacity cost), not as a sum of individually-realized per-user worst cases** (which would
be an unrealistically pessimistic and mathematically wrong model, since it implicitly assumes
100% of the user base hits its ceiling simultaneously — a scenario queueing theory exists
specifically to avoid having to plan against literally, by instead modeling realistic concurrent
utilization).

**Observed, restated from Part 2.5 for directness.** Erlang B/C's traffic-intensity unit (Erlangs)
is computed from *call volume × average holding time*
([javacodegeeks.com](https://www.javacodegeeks.com/2026/08/sizing-thread-pools-with-century-old-telecom-math-erlangs-loss-and-delay-formulas.html)) —
**Inference**, the direct Eulen-shaped analog is *(active sessions during the peak window) ×
(average inference time consumed per session)*, which is exactly the quantity a exam-period-scaled
version of the NBER/Anthropic usage figures (Part 3) plus the Quizlet timing curve (Part 5) would be
used to estimate, feeding a GPU-capacity sizing calculation structurally identical to what
`USAGE_LIMIT_RESEARCH.md` Part 2.1/4.1 already builds for steady-state cost, just re-run at a
peak-concurrency input instead of an average one.

### 6.4 Which one actually matters more for solvency risk — a direct answer

**Inference, answering the brief's explicit question.** For Eulen specifically, **the aggregate/
concurrent case matters more, and by a wide margin**, for three compounding reasons all established
above: (1) the per-user worst case is *already* fully bounded by design (§6.1) — there is no
scenario where it grows unexpectedly, so it carries no genuine tail risk once the credit values are
set; (2) Eulen launches with a small user base, which the insurance-portfolio framework identifies
as precisely the regime where aggregate risk is least diversified away (§6.2); and (3) Eulen's
specific usage driver — the academic calendar — is a textbook *correlating* mechanism, the exact
opposite of the independence assumption that makes per-user worst-case-summed-across-users an
adequate approximation for a typical SaaS product. **The practical implication: the founders'
"cost modeling" effort should weight capacity-and-concurrency modeling (an infrastructure
provisioning question, closest in method to Part 2.1's GPU-cost formula re-run at peak load, per
§6.3) at least as heavily as, and arguably above, further refinement of the per-credit-cost and
per-tier-ceiling arithmetic `USAGE_LIMIT_RESEARCH.md` Part 4 already worked through — that
arithmetic answers "is any one user's maximum possible bill acceptable," which this document's
research indicates is the less dangerous of the two questions Eulen actually faces.**

---

## Part 7 — Synthesis: a recommended method for Eulen, given no real usage data exists yet

### 7.1 Recommended method for (a) an initial expected-usage distribution assumption

**A three-layer construction, each layer drawing on a different Part of this document, because no
single source supplies the whole picture:**

1. **Distribution shape (Part 1).** Do not assume a normal or uniform distribution for per-user
   credit consumption. Assume a heavy right-skewed shape consistent with the sourced P95:P50 ratios
   found across every comparable category in this research (Part 1.1) — the "Enterprise SaaS: 6–17×"
   and "enterprise coding-assistant P95 developers: 17× more requests than P50" figures are the
   closest sourced analogs to Eulen's own product shape (a subscription productivity/study tool with
   metered, heterogeneous-cost actions). **Recommend, as a starting assumption to replace once real
   data exists: model per-user 5-day-window consumption as log-normal or Pareto-tailed with a
   P95:P50 ratio in the ~8–15× range** — the midpoint of the sourced Enterprise SaaS band, chosen
   over the more extreme social-platform ratios (70×–550×) because Eulen's action costs, unlike a
   social platform's, are bounded per-session by what a student can plausibly do in one sitting (a
   qualitative judgment call this document states explicitly as its own reasoning, not a sourced
   number).
2. **Baseline volume (Part 3.1).** Anchor the *median* user's expected volume to the NBER/OpenAI
   population-average figure (≈3.7 messages/day) as an outside-view baseline for a general AI
   chat product, then apply the Part 3.2 finding that a study-tool-specific product plausibly runs
   *higher* engagement during active-use periods than a general assistant (the "students spend 27%
   more time per session" secondary-sourced figure, treated as directional corroboration only, per
   its own flagged reliability caveat) and *near-zero* between terms — i.e., **do not treat 3.7
   messages/day as Eulen's expected steady-state median; treat it as an anchor for what a general
   chat assistant looks like on an average day across its whole calendar, then apply the seasonal
   multiplier in the next step to get Eulen's own expected shape.**
3. **Seasonal/timing multiplier (Part 5).** Apply the Quizlet/Google-Trends timing curve (a 128–
   141% climb over the 30 days before an exam, replicated across four academic years) as the
   *shape* of Eulen's expected demand curve across an academic term — not flat, not randomly
   distributed, but ramping sharply into exam windows and presumably falling steeply after — and
   treat the Anthropic tax-deadline finding (an 8× single-day spike for a task category tied to a
   hard calendar deadline, Part 3.1) as the outer bound for how sharp a *single-day* peak within
   that ramp could plausibly be for exam-day usage specifically.

**This three-layer assumption should be explicitly documented as provisional** — exactly the same
posture `USAGE_LIMIT_RESEARCH.md` Part 4.2 already takes toward its own cost-based launch numbers —
with a stated recalibration trigger once real data exists (the same "first 30 days / first 1,000
active users, whichever comes first" pattern that document already proposes, extended here to cover
distribution shape and seasonal timing, not just the flat credit numbers).

### 7.2 Recommended method for (b) a defensible worst-case cost exposure figure — both per-user and aggregate

**Per-user (the easier, already-solved half):** compute directly from the design, per
`USAGE_LIMIT_RESEARCH.md` Part 1.4/4.3 — `(5h bucket credits + 5d bucket credits) × real cost per
credit`, a closed-form number with zero forecasting uncertainty once the credit values are set.
**No further methodology is needed here beyond what that document already provides** — this
document's contribution is Part 6.4's finding that this number, while easy and fully defensible, is
**not the dominant solvency risk**, and should not consume disproportionate modeling effort relative
to the aggregate case.

**Aggregate/concurrent (the harder, genuinely open half — this document's central deliverable):**
model it as a **queueing-capacity problem with a correlated-demand input**, not as a summed
per-user worst case:

1. Estimate peak concurrent active-user count during an exam-period peak by applying the §7.1
   seasonal multiplier to whatever base active-user projection the founders' growth model produces
   (a number this document cannot supply — it is a business projection, not a research finding),
   **explicitly accounting for cross-institution calendar correlation being an open, currently-
   unresolved input** (Part 5.2, point 1) — i.e., state the aggregate worst case as a function of
   "what fraction of the launch cohort shares a synchronized exam calendar," since this document
   found no way to resolve that fraction from public data.
2. Convert peak concurrent users into an Erlang-shaped traffic-intensity figure (concurrent
   sessions × average per-session inference time, Part 6.3), using whichever throughput/cost
   inputs describe the serving arrangement in force (`INFERENCE_PROVIDER_COMPARISON.md` for
   the managed provider Eulen actually uses; `USAGE_LIMIT_RESEARCH.md` Part 2.1/4.1's RunPod A100
   pricing, vLLM throughput proxy and 3× duty-cycle discount only for the self-hosted
   comparison) — **re-run at peak-concurrency utilization instead
   of the steady-state duty-cycle assumption that document used**, since duty-cycle underfill is
   specifically a *low*-concurrency phenomenon (per the introl.com finding that document already
   cites) that should not be assumed to hold during a deliberately-modeled peak.
3. Size infrastructure to a deliberate multiple of that peak-concurrency estimate, following the
   Shopify pattern directly (Part 2.2/5.1): test to some chosen multiple of the modeled peak (their
   own precedent used 150% of a known baseline, then stress-tested further via Game Days beyond
   that for genuinely unprecedented load) — since Eulen has no "last year" at all, the Shopify
   Game-Day-style approach (deliberately simulate the modeled peak-plus-margin scenario and observe
   where it actually breaks) is the more defensible version of this step than picking a multiplier
   by analogy alone.
4. **Treat the resulting figure as a capacity/infrastructure-spend number, not a per-user
   pricing input** — its output is "how much GPU capacity must be provisioned or reservable for
   exam weeks," which is a distinct budget line from the per-tier COGS ceilings
   `USAGE_LIMIT_RESEARCH.md` Part 4.3 already computes, and should be evaluated against Eulen's
   actual infrastructure elasticity plan (on-demand burst capacity vs. reserved capacity sized to
   average load) rather than folded into the per-credit cost figure.

### 7.3 What this document could not resolve, stated plainly

Consistent with this document's own citation discipline: three genuine gaps remain, and none of
them should be silently assumed away in implementation. **(1)** No academic-study-tool competitor
publishes real usage-distribution data (Part 3.2) — Eulen's initial distribution assumption is
necessarily built from adjacent analogs (general chatbot volume + search-behavior timing), not a
direct comparable, and should be flagged as such wherever it informs a real decision. **(2)** The
degree of exam-calendar correlation across Eulen's actual early user base — the single most
consequential input to the aggregate worst-case model in §7.2 — is not knowable pre-launch and
depends on go-to-market decisions (which universities/programs Eulen launches with first) outside
this document's scope. **(3)** Whether Aimware plans a beta/pilot cohort before general availability
(Part 2.4) — the only method in this whole document capable of producing genuine Eulen-specific data
before full launch — is a founder decision this document surfaces but does not assume an answer to.
No closed beta appears in `EULEN_BACKEND_IMPLEMENTATION_PLAN.md` §0.2 (which governs feature gating,
not go-to-market), so a pilot cohort remains undecided and the model rests on comparable benchmarks
until one exists.

---

## Sources

- `USAGE_LIMIT_RESEARCH.md` (this repository) — enforcement algorithm, cost-based/competitor-based
  calibration, percentile-sizing precedent, credit-weighting formula
- `EULEN_COMPETITIVE_LANDSCAPE.md` and underlying `docs/evaluations/competitors/*_RESEARCH.md` reports (this repository) —
  competitor limit structures, the "Coffee Break" cliff-edge finding
- [hivebrite.io/glossary/90-9-1-rule](https://hivebrite.io/glossary/90-9-1-rule/)
- [wbcomdesigns.com/power-user-curve-online-community](https://wbcomdesigns.com/power-user-curve-online-community)
- [uxtigers.com/post/p50-vs-p95](https://www.uxtigers.com/post/p50-vs-p95)
- [anthropic.com/research/economic-index-june-2026-report](https://www.anthropic.com/research/economic-index-june-2026-report)
- [a16z.com/taming-the-tail-adventures-in-improving-ai-economics](https://a16z.com/taming-the-tail-adventures-in-improving-ai-economics/)
- [tianpan.co/blog/2026-04-17-pricing-ai-features-unit-economics](https://tianpan.co/blog/2026-04-17-pricing-ai-features-unit-economics)
- [prediko.io/forecasting-demand-planning/demand-forecasting-new-products](https://www.prediko.io/forecasting-demand-planning/demand-forecasting-new-products)
- [blog.bytebytego.com/p/how-shopify-prepares-for-black-friday](https://blog.bytebytego.com/p/how-shopify-prepares-for-black-friday)
- [dev.to/ravikantshukla — Scaling for Surges](https://dev.to/ravikantshukla/scaling-for-surges-how-e-commerce-giants-handle-black-friday-big-billion-day-traffic-32o4)
- [getknit.dev/blog/10-best-practices-for-api-rate-limiting-and-throttling](https://www.getknit.dev/blog/10-best-practices-for-api-rate-limiting-and-throttling)
- [gravitee.io/blog/rate-limiting-apis-scale-patterns-strategies](https://www.gravitee.io/blog/rate-limiting-apis-scale-patterns-strategies)
- [momentslog.com/development/api-rate-limit-budget-checklist](https://www.momentslog.com/development/api-rate-limit-budget-checklist-how-to-prevent-customer-facing-throttling-before-launch)
- [javacodegeeks.com — Sizing Thread Pools with Century-Old Telecom Math](https://www.javacodegeeks.com/2026/08/sizing-thread-pools-with-century-old-telecom-math-erlangs-loss-and-delay-formulas.html)
- [metricgate.com/blogs/capacity-planning-erlang-b-c](https://metricgate.com/blogs/capacity-planning-erlang-b-c/)
- [nber.org/papers/w34255](https://www.nber.org/papers/w34255) /
  [PDF](https://www.nber.org/system/files/working_papers/w34255/w34255.pdf)
- [openai.com/index/how-people-are-using-chatgpt](https://openai.com/index/how-people-are-using-chatgpt/)
- [zebracat.ai/post/chatgpt-usage-statistics](https://www.zebracat.ai/post/chatgpt-usage-statistics) (secondary, flagged)
- [key2optics.com/campus-internet-bandwidth-how-much-do-you-really-need](https://key2optics.com/campus-internet-bandwidth-how-much-do-you-really-need/) (unsourced figure, flagged)
- Stacker/Quizlet Google Trends study — [lascrucesbulletin.com](https://www.lascrucesbulletin.com/premium/stacker/stories/when-panic-hits-new-data-maps-the-moment-students-start-studying,169203),
  [wsbtv.com](https://www.wsbtv.com/news/when-panic-hits-new/HSBZE633LY7S3L2TDRMLF2WJPU/) (fetch geo-blocked, figures recovered via search index, flagged)
- [riverbed.com — Intuit/TurboTax case study PDF](https://www.riverbed.com/riverbed-wp-content/uploads/2023/02/0133_RVBD_Intuit_CS_US_032715_Web.pdf)
- [medium.com/intuit-engineering — TurboTax moves to Kubernetes](https://medium.com/intuit-engineering/turbotax-moves-to-kubernetes-an-intuit-journey-part-1-aa861c061a11)
- [arxiv.org/pdf/2605.16699 — Your SaaS Is an Insurance Product](https://arxiv.org/pdf/2605.16699)
- [firgelliauto.com/blogs/engineering-calculators/factor-of-safety-calculator](https://www.firgelliauto.com/blogs/engineering-calculators/factor-of-safety-calculator)
