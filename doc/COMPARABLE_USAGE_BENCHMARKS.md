# Comparable Usage Benchmarks — Message Length, Session Shape, and Cram-Session
# Stress-Testing for Eulen's Credit Allowance

**Status:** The real-world calibration research behind Eulen's credit allowance, addressing a
different sub-problem from `USAGE_FORECASTING_METHODOLOGY.md`. That document built a
pre-launch *distribution-shape* methodology (heavy-tailed, P95:P50 ratios, seasonal timing curves)
from population-level message-*count* data (NBER/OpenAI's ~3.7 messages/user/day) and exam-season
*search-volume* timing data (the Quizlet/Google Trends 128–141% pre-exam climb). It explicitly did
not — and stated it could not, from the sources it had — address **token length per message**,
**messages-per-session for tutoring products specifically**, or **what a genuinely intensive
multi-hour single-sitting session looks like**. This document supplies those three missing inputs,
plus a real-world-calibrated comparable for RAG-context input-token sizing, and closes with a
direct evidence-grounded read on whether a candidate **731 credits/5-hour, 1,624 credits/5-day**
Mach allowance (1 credit = 1 Low-reasoning message ≈ 800 input + 700 output = 1,500 total tokens,
per `USAGE_LIMIT_RESEARCH.md` §3.3/§4.1, confirmed **ASSUMED**, no Eulen-specific traffic data
exists) was sufficient, tight, or inadequate. Its verdict — the 5-hour window generously sized,
the 5-day:5-hour ratio too tight and needing widening to 3.0–3.5× — is what produced the shipped
values in `AIMWARE_CONCEPT.md` §4.8.1 (`EULEN_UNIT_ECONOMICS.md` §10.3).

**Method.** `WebSearch`/`WebFetch` only, no live browser automation. Every claim is marked
**Observed** (cited, sourced) or **Inference** (this document's own reasoning connecting sourced
facts to Eulen's situation), matching the citation discipline of
`USAGE_FORECASTING_METHODOLOGY.md` and `USAGE_LIMIT_RESEARCH.md`. Several sub-questions turned up
**no good public data** — as instructed, this is stated plainly rather than stretched from a weak
source. Two PDF fetches (the ThoughtTrace paper's full body, the Tutor CoPilot paper, the LearnLM
PDF, the Chrysalis PDF) returned binary/unreadable content on first attempt; where an HTML mirror
existed (`arxiv.org/html/...`) it was used instead and is cited as such. Where no readable mirror
existed and a claim could only be recovered from a search-index summary rather than a directly
rendered page, that is flagged inline, in the same way `USAGE_FORECASTING_METHODOLOGY.md` §3.2
flagged its own geo-blocked Stacker/Quizlet fetch.

---

## Part 1 — Real message/response token length in production and near-production chat logs

### 1.1 General-purpose chat: two large, real, published conversation-log datasets

**Observed — WildChat (ICLR 2024), built from over 1 million real ChatGPT conversations collected
via a free-access ChatGPT-equivalent interface offered in exchange for logging** — genuine organic
user traffic, not a lab study: **1,039,785 conversations, ~2.6 million user-assistant turns**.
Table 1 of the paper, computed with the Llama-2 tokenizer, reports **mean user-message length
295.58 tokens** (SD 1,609.18 — an extremely long right tail) and **mean assistant-response length
441.34 tokens** (SD 410.91)
([arxiv.org/html/2405.01470](https://arxiv.org/html/2405.01470)). **Observed — turn structure**:
average **2.52 turns per conversation**; ~41% of conversations are multi-turn; only ~3.7% run
beyond 10 turns (same source). **Observed — task mix**, from a 1,000-conversation English-language
sample: assisting/creative writing 61.9%, analysis/decision explanation 13.6%, coding 6.7%, factual
information 6.3%, math reasoning 6.1% (same source) — **Inference**: this task mix is
general-purpose-chat-shaped, not educational-Q&A-shaped (creative writing dominates, factual
information and math reasoning combined are barely more than 12%), so WildChat's averages are a
useful general-chat anchor but not a study-tool analog on their own.

**Observed — LMSYS-Chat-1M (ICLR 2024), 1 million real conversations logged from Chatbot Arena and
a public demo across 25 models and 150+ languages** — also genuine organic traffic, not a lab
study: **mean user-prompt length 69.5 tokens/turn, mean response length 214.5 tokens/turn** (Llama-2
tokenizer), **average 2.0 turns/conversation**, and **over 90% of conversations fall under 1,000
total tokens**
([ar5iv.labs.arxiv.org/html/2309.11998](https://ar5iv.labs.arxiv.org/html/2309.11998)). **Inference
— why WildChat and LMSYS disagree by roughly 2–3×** on message length: LMSYS-Chat-1M's traffic is
disproportionately drawn from Chatbot-Arena-style side-by-side model comparisons, which structurally
favor short, single-shot test prompts; WildChat's free-tool traffic looks more like organic
day-to-day ChatGPT usage, including longer pasted content and multi-paragraph creative-writing
requests. **Both are real, both are large-sample, and they bracket a real range (roughly 280–740
total tokens per user-turn-plus-response-turn pair) rather than converging on one number** — this
document treats that bracket, not either endpoint alone, as the general-chat anchor.

### 1.2 Tutoring-specific message length: two real (if small or floor-constrained) studies

**Observed — LearnLM (Google DeepMind, arXiv 2412.16429), a controlled scenario-based evaluation
purpose-built to compare an education-tuned model against general-purpose models on identical
tutoring scenarios**: 186 educators role-played learners across 2,360 conversations (58,459 total
learner+model messages), assessed by 248 pedagogy experts. **Observed — response length**: LearnLM
averaged **174 words/turn**, versus Gemini 1.5 Pro 130 words/turn, GPT-4o 137 words/turn, and Claude
3.5 Sonnet 179 words/turn. **Observed — turns/conversation**: LearnLM 11.0, Gemini 1.5 Pro 10.3,
GPT-4o 10.1, Claude 9.7
([arxiv.org/html/2412.16429v1](https://arxiv.org/html/2412.16429v1)). **This document flags an
explicit ceiling-effect caveat the source itself states**: participants were required to sustain "a
minimum of 10 conversational turns," so the observed ~10–11 average is a **floor set by study
design, not an organically emergent session length** — it says the models can and do sustain
substantive tutoring exchanges of that length, not that a real unprompted student session runs to
exactly that length.

**Observed — a small (n=31 completers of 36 recruited) but directly relevant controlled study
(arXiv 2510.05271, "Chrysalis")** compared an AI-tutoring interaction mode against a
learning-by-teaching mode, with the AI tutor's own response **artificially capped at 50–100
words "to mitigate cognitive overload"** — a designed constraint, flagged explicitly, not organic
response length. **Observed — Table 2 figures**: median words per *message* in AI-tutoring mode
**9.0** (IQR 13.0) versus learning-by-teaching mode **26.0** (IQR 45.0); median words per
*conversation* **283.5** (tutoring) versus **564.5** (teaching)
([arxiv.org/html/2510.05271](https://arxiv.org/html/2510.05271)). **Inference**: the low 9.0-word
median is almost certainly the *student's* half of the exchange skewing the blended per-message
median down (a student asking a short question, per turn, is entirely consistent with LMSYS-Chat-1M's
similarly short 69.5-token/~52-word user-prompt average in §1.1) — this is corroborating, not
contradictory, evidence that the human side of a tutoring exchange tends to be short regardless of
how long the AI's answer runs.

### 1.3 Figures explicitly excluded or down-weighted, and why

**This document found and deliberately did not treat as reliable**: (1) a widely-surfacing claim of
"OpenAI: 400 input/200 output tokens per conversation" and "Anthropic: 2,000 input/500 output
tokens" from a pricing-comparison blog (`costlens.dev`) — on direct inspection this article cites
**no source or dataset**, only its own "Real-World Cost Examples" illustrations, and its own
disclaimer names only vendor *pricing pages*, not usage data, as its basis. **Not cited as fact
anywhere below.** (2) A claim of "~600 input/400 output tokens per Perplexity query," recurring
across several SEO/pricing-comparison sites with no visible underlying methodology or first-party
citation — included in Part 4 only as a directional, explicitly-flagged data point, not weighted
as primary. (3) An earlier search pass surfaced apparent ThoughtTrace-paper figures ("median 13
tokens" for user prompts, "~561 tokens" for assistant responses) via search-index summarization;
**direct fetches of both the PDF and the HTML mirror could not independently confirm these specific
numbers** (the HTML mirror surfaced turn-count statistics — median 8 turns, versus 2 for
WildChat/LMSYS — but not the token-length figures). Given this document could not verify them
against the source text itself, **they are not used as a cited figure below**, though the
turn-count finding (which *was* independently confirmed) is used in Part 2. Separately,
**ThoughtTrace's underlying population is Prolific-recruited crowdworkers paid to converse with a
custom chatbot service, not organic product traffic** — even where its numbers are confirmable, they
are a different kind of sample than WildChat/LMSYS's real usage logs, and are flagged as such
wherever referenced.

### 1.4 Synthesis — a realistic tokens-per-message estimate for Eulen

**Inference.** Two real, large-sample, organic-traffic datasets (WildChat, LMSYS-Chat-1M) bracket
general-purpose per-exchange length at roughly **280–740 total tokens** (user + assistant combined),
with the lower end reflecting quick single-shot queries and the higher end reflecting WildChat's
more writing-heavy, longer-context traffic mix. Tutoring-specific data points toward **shorter
student turns and moderately long tutor-response turns** — the Chrysalis student-side 9-word median
and the LearnLM tutor-side ~130–180 words/turn (≈170–235 tokens at the standard ~0.75
words-per-token English ratio,
[uintent.com/case-studies-und-blog/everything-you-need-to-know-about-token-chatgpt](https://www.uintent.com/case-studies-und-blog/everything-you-need-to-know-about-token-chatgpt))
are directionally consistent with the low end of the WildChat/LMSYS general-chat bracket, not above
it. **No source found in this pass — general-chat or tutoring-specific — puts a typical real
exchange anywhere close to Eulen's own ASSUMED 1,500-token (800 input + 700 output) baseline for a
non-RAG-augmented Low-reasoning message.** Every real dataset examined here comes in at or below
that figure on the *output* side specifically (WildChat's 441-token assistant-response mean is the
highest observed assistant-response figure in this entire research pass, and it is still well under
700). **This is the central finding of Part 1**: Eulen's existing 700-output-token assumption looks
*generous relative to observed reality* for an ordinary chat exchange, not thin — the real
per-message token risk, if any, sits on the input side, specifically on turns carrying RAG-retrieved
context, which Part 4 addresses directly.

---

## Part 2 — Messages-per-session for AI tutoring/study products specifically

### 2.1 Khanmigo — a real, stated gap

**Observed** — the only concrete figures found are aggregate and adoption statistics, not per-session
intensity data: Khanmigo runs **~269,000 interactions on a typical weekday during the school year**
(a platform-wide aggregate, not a per-user or per-session figure)
([aiforcause.org/stories/khanmigo-ai-tutor](https://aiforcause.org/stories/khanmigo-ai-tutor)), and
**only ~15% of students with Khanmigo access engage with it regularly**, cited directly from Khan
Academy's own public redesign announcement
([edtechinnovationhub.com](https://www.edtechinnovationhub.com/news/only-15-percent-of-students-with-access-to-khanmigo-actually-use-it-khan-academy-admits)).
**A targeted independent-research search surfaced one dataset with session-shaped numbers, but not
messages-per-session**: 563 treated students, 16 schools, 100,017 logged "exercise sessions," of
which students sent any message in only 9,362 — a **help-seeking rate, not a message-count**, and
the source does not report an average messages-per-session figure at all. **This document does not
manufacture a messages-per-session estimate for Khanmigo from these numbers** — stated plainly, as
instructed, rather than stretched.

### 2.2 Duolingo Max — a real finding, but a negative one for direct comparability

**Observed** — Duolingo's own AI conversation feature ("Video Call with Lily") is **architecturally
capped short by design**: calls "typically run about one to three minutes now, growing longer as you
advance, but they're still capped and guided," even though "Duolingo more than doubled the average
number of words spoken per user per Video Call session" year-over-year
([beginnersinai.org/duolingo-max-explained](https://beginnersinai.org/duolingo-max-explained/)).
**Inference**: this is directly informative, but as a *negative* comparable — Duolingo's own product
decision was to *not* let AI-tutoring sessions run open-ended, capping them at 1–3 minutes rather
than sizing a usage allowance around organic session length the way Eulen's design does. It confirms
that at least one AI-tutoring competitor treats "how long should an AI conversation run" as a
product-design lever to constrain, not a usage pattern to accommodate — a different design
philosophy than Eulen's own open-ended-chat-plus-credit-ceiling approach, and not a source of a
transferable messages-per-session number.

### 2.3 Photomath, Chegg — a real, stated gap

**Observed** — targeted searches for Photomath and Chegg/CheggMate usage-intensity data (questions
per session, messages per session) returned **only download counts, general product-scope
descriptions, and small independent classroom studies with pre/post-test designs (not usage-shape
data)**
([researchgate.net/publication/379420180](https://www.researchgate.net/publication/379420180_Utilization_of_Photomath_Among_Grade_7_Junior_High_School_Students);
[businessofapps.com/data/chegg-statistics](https://www.businessofapps.com/data/chegg-statistics/)).
**No usage-distribution or messages-per-session data was found for either product.** This mirrors
exactly the gap `USAGE_FORECASTING_METHODOLOGY.md` §3.2 already documented for Quizlet/Course
Hero/Chegg at the population level — extended here to confirm it also holds at the
per-session-message level, and for Photomath specifically (not previously checked).

### 2.4 The one genuinely session-shaped AI-tutoring duration figure found

**Observed** — a pre-publication Harvard study (194 undergraduate physics students, Fall 2023,
currently under peer review) found: **median AI-tutoring session duration 49 minutes**, versus a
60-minute classroom period; **70% of AI-tutored students completed in under 60 minutes; 30% chose to
spend more time**
([researchsquare.com/article/rs-4243877/v1](https://www.researchsquare.com/article/rs-4243877/v1),
via
[drphilippahardman.substack.com/p/ai-tutors-double-rates-of-learning](https://drphilippahardman.substack.com/p/ai-tutors-double-rates-of-learning)).
**This source does not report messages-per-session** — only wall-clock duration. **Inference**: this
is nonetheless useful as an independent, real (if small-sample and not-yet-peer-reviewed) data
point that a genuine, focused AI-tutoring study session — not a cram session, an ordinary one — runs
on the order of **45–70 minutes**, which is the single closest sourced analog this research pass
found to "how long does a normal study session with an AI tutor actually run."

### 2.5 Synthesis for Part 2

**Inference.** No tutoring-specific product in this research pass publishes a clean
messages-per-session figure for organic student usage — this is a real, stated gap, consistent with
`USAGE_FORECASTING_METHODOLOGY.md`'s finding that no academic-study-tool competitor publishes
usage-distribution data at all. What can be assembled from adjacent, partial sources: **(1)** a
normal focused AI-tutoring session runs **roughly 45–70 minutes** (§2.4, one real if
small/pre-print source); **(2)** substantive tutoring exchanges can and do sustain **~10+ turns**
without users disengaging (§1.2, LearnLM, though floor-constrained by study design); **(3)** at
least one direct AI-tutoring competitor (Duolingo Max) deliberately caps session length rather than
sizing for organic use, which is informative about industry practice but not a transferable number.
**Combining (1) and (2) as a reasoned extrapolation, not a cited figure**: if a normal 45–70 minute
study session sustains a pace anywhere from one exchange every 2–4 minutes (a plausible
read-question/think/type/read-answer/digest cadence, consistent with the Chrysalis student-message
brevity and LearnLM's substantive-tutor-response length both requiring real reading time) up to a
brisker one exchange every 1–2 minutes for quick factual lookups, **a normal single study session
plausibly runs approximately 15–35 user-assistant exchanges** — this is this document's own
extrapolation, explicitly labeled **Inference**, not a sourced figure, because no source in this
entire research pass reports it directly.

---

## Part 3 — Heavy-use / cram-session-specific data

### 3.1 Companion-chatbot heavy-session data — sourced, but with a fetch-verification caveat

**Observed, with the verification caveat stated up front**: a mixed-methods survey of 404 regular
companion-chatbot users (arXiv 2410.21596) is reported — via this research pass's search-index
summary of the paper, since a direct PDF fetch returned only binary/unreadable stream data and no
HTML mirror was found — to find **42.6% of users report typical sessions of 15–30 minutes**, and
**only 1.28% of users report sessions exceeding 4 hours**. **This document flags this exactly as
`USAGE_FORECASTING_METHODOLOGY.md` §3.2 flagged its own geo-blocked Stacker source**: the specific
numeric claim is distinctive enough to be unlikely to be a summarization artifact, but it was not
independently confirmed against directly-rendered source text in this pass, and should be treated
with that caveat. **Inference — relevance to Eulen despite being a different product category**:
this is the closest sourced figure found anywhere in this research pass to a direct answer on "what
fraction of even the heaviest AI-product users sustain genuinely multi-hour single sessions" — and
the answer, for a product category (companion chatbots) generally understood to have *unusually*
sticky, long-session usage compared to utility chat, is **under 1.3%**. This is directional evidence
that Eulen's own cram-night scenario, even if real, is very likely to be an outlier behavior within
its own user base, not typical usage even among engaged/heavy users — reinforcing
`USAGE_FORECASTING_METHODOLOGY.md` Part 1's heavy-tailed-distribution finding at the *session*
level, not just the *user* level.

### 3.2 The extreme technical ceiling: XiaoIce

**Observed** — Microsoft's XiaoIce design paper (arXiv 1812.08989) documents the **longest recorded
message-based conversation at 29 hours 33 minutes and 7,151 turns**, and a longest voice conversation
exceeding 6 hours across 53 topics in 8 domains. **Inference**: this is a genuine extreme-outlier
data point, not a representative one — it demonstrates that sustained, many-hour, many-hundred-turn
single sessions are *technically and behaviorally possible* for at least some users of at least some
chat products, which matters for Eulen's architecture (the system must not silently break or degrade
under an outlier session), but **this document explicitly does not treat XiaoIce's outlier as a
planning baseline for "what a cram session looks like"** — at ~4 turns/minute sustained for
29.5 hours, it represents an emotionally-driven companion-chatbot usage pattern with no direct
academic-study analog, and per §3.1's own sourced finding, even sustained multi-hour sessions of
*any* kind are a sub-2% behavior among heavy users of a stickiness-optimized product category.

### 3.3 The most load-bearing comparable found in this entire research pass: OpenAI's own real-world-calibrated rolling-window rate limits

**Observed — OpenAI publishes, and actively tunes, its own rolling-window message caps for ChatGPT's
paid tier**, and this is architecturally the closest real-world precedent to Eulen's own dual
rolling-window (5-hour/5-day) design found anywhere in this research pass. Multiple independently
operated tracking sites, checked against each other for consistency rather than relied on singly,
converge on the same current figures: **ChatGPT Free: 10 messages per 5-hour window** (on GPT-5);
**ChatGPT Plus ($20/month): 150–160 messages per 3-hour rolling window**, with the exact number
fluctuating between roughly 80 and 160 over recent months as OpenAI adjusts for server load
([northflank.com/blog/chatgpt-usage-limits-free-plus-enterprise](https://northflank.com/blog/chatgpt-usage-limits-free-plus-enterprise);
corroborated independently by
[glbgpt.com/hub/chatgpt-plus-limits-explained](https://www.glbgpt.com/hub/chatgpt-plus-limits-explained-what-users-need-to-know-in-2025/)
and
[customgpt.ai/chatgpt-plus-limits-2026](https://customgpt.ai/chatgpt-plus-limits-2026/)). **This
document was not able to independently confirm these exact figures against OpenAI's own
help.openai.com page directly in this pass** (searches for the official page did not surface a
directly fetchable result) — flagged accordingly — **but three independently operated tracking
sites converge on the same 150–160/3hr figure for the same tier at the same time**, which is
meaningfully stronger corroboration than any single unsourced blog claim used elsewhere in this
document, and this document treats it as reliable on that basis.

**Inference — why this is the single most directly useful comparable in this whole research pass.**
Unlike every academic dataset in Parts 1–2, this number is not a research sample — it is **a live
product decision, made by an engineering organization with real usage telemetry Eulen does not have,
about exactly the question Eulen is trying to answer**: how many messages should a paid-tier user be
allowed to send before a rolling window resets. Scaling OpenAI's own **3-hour** figure to Eulen's
**5-hour** window shape at the same rate (150–160 messages ÷ 3 hours × 5 hours) gives an
**equivalent-rate estimate of roughly 250–270 messages per 5 hours** — this is **Inference**, a
linear rescaling, not a claim that message rate is actually constant across window lengths (real
usage would plausibly taper somewhat over a longer window, making this a conservative,
if-anything-too-high estimate). Eulen's proposed **731 credits per 5-hour window**, if entirely
consumed as Low-reasoning 1-credit messages, is **roughly 2.7–2.9× that rate-scaled OpenAI-Plus
comparable**, and about **4.5–4.6× OpenAI's actual, unscaled, real 3-hour figure**. **This is a
significant and concrete finding for the sufficiency question**: a directly comparable, real,
telemetry-informed competitor ceiling — for a nominally pricier tier ($20/mo Plus vs. Eulen's $10/mo
Mach) — sits well inside Eulen's proposed allowance, not near or above it.

### 3.4 Anecdotal power-user figures — flagged, not relied upon

**Observed, but explicitly anecdotal**: Reddit-sourced commentary repeatedly characterizes ChatGPT
power users as routinely hitting "50–100+ prompts/day" before upgrading to the $200/month Pro tier
(uncapped)
([aitooldiscovery.com/guides/chatgpt-pro-reddit](https://www.aitooldiscovery.com/guides/chatgpt-pro-reddit)).
**This is not a measured statistic and is not cited as one** — it is included only because it is
directionally consistent with, and does not contradict, the OpenAI's-own-rate-limit finding in
§3.3: a genuinely heavy user hitting a 150–160/3hr cap repeatedly across a day would organically
land in that 50–100+/day range purely from re-hitting the window multiple times, which is internally
consistent rather than a separate corroborating data point.

### 3.5 Synthesis for Part 3

**Inference.** Three real findings, of different strength, converge on the same directional
conclusion: **(1)** even in a product category understood to be unusually session-sticky (companion
chatbots), sustained multi-hour single sessions are a sub-2% behavior even among self-selected heavy
users (§3.1) — genuine multi-hour cram sessions are a real but statistically rare tail event, not a
typical session shape, consistent with `USAGE_FORECASTING_METHODOLOGY.md` Part 1's heavy-tailed
finding applied at the session level; **(2)** a technical ceiling for what a single session *can*
sustain (XiaoIce) is far beyond anything a realistic cram scenario needs to be sized against, and
should inform architecture (no silent breakage on an outlier session) rather than credit-allowance
sizing; **(3)** the single most load-bearing, real-world-telemetry-informed comparable found in this
entire research pass — OpenAI's own paid-tier rolling-window cap — sits at roughly **35–40% of
Eulen's proposed 731-credit/5-hour allowance** even under a generous linear rescaling, and Eulen's
allowance is priced at half of OpenAI Plus's $20/month.

---

## Part 4 — Realistic RAG-grounded input-token volume

### 4.1 General production-RAG chunk-size and retrieval-count practice

**Observed** — the consistently repeated range across multiple independent RAG engineering guides is
**chunk sizes of roughly 128–512 tokens** (smaller favoring precise fact retrieval, larger favoring
broader context)
([machinelearningplus.com/gen-ai/optimizing-rag-chunk-size](https://machinelearningplus.com/gen-ai/optimizing-rag-chunk-size-your-definitive-guide-to-better-retrieval-accuracy/);
[milvus.io/ai-quick-reference/what-is-the-optimal-chunk-size-for-rag-applications](https://milvus.io/ai-quick-reference/what-is-the-optimal-chunk-size-for-rag-applications)),
with **most production RAG systems retrieving 5–15 chunks per query** (same sources). **Inference —
arithmetic from these two Observed ranges**: a naive, uncompressed combination of chunk size ×
retrieval count spans roughly **640 tokens (5 × 128) to 7,680 tokens (15 × 512)** of raw retrieved
context per query, before any relevance filtering or compression — confirming the brief's own
prior of "a few hundred to a few thousand tokens" as the right general order of magnitude, while
showing the range is wide enough that the specific position within it matters a great deal for
Eulen's own cost model.

### 4.2 A first-party technical disclosure on production RAG context sizing

**Observed — Perplexity's own engineering research blog** (a first-party technical source from a
company running RAG-grounded search at genuine production scale) states that **retrieved source
documents average over 10,000 tokens each before compression**, and that a compression stage brings
this down to **an average of only 200 tokens per document while achieving 95% accuracy on the
SimpleQA benchmark** — described in the source as "a compression ratio of more than 50." The same
source reports that introducing this compression step reduces **query-level token usage by 10% to
70%** depending on the benchmark, and increases the proportion of "vital" (relevant) tokens per
retained snippet by 63% on average
([research.perplexity.ai/articles/query-aware-context-compression-for-better-snippets](https://research.perplexity.ai/articles/query-aware-context-compression-for-better-snippets)).
**Inference — direct relevance to Eulen.** This is strong evidence for two things simultaneously:
**(a)** raw, uncurated retrieved source material for a real grounded-search product is *far* larger
than the 4.1 chunk-size figures alone would suggest (10,000+ tokens per document is an order of
magnitude above a single 128–512-token chunk) — meaning if Eulen's Elicit-grounded turns ever pull
in long, uncompressed passages rather than pre-chunked short excerpts, input tokens on those turns
could run well above the 800-token ASSUMED baseline; **(b)** a well-engineered production system
deliberately compresses that raw material down to roughly **200 tokens of genuinely load-bearing
content per retrieved document** — meaning a well-built RAG pipeline retrieving, say, 3–5 compressed
documents would land around **600–1,000 tokens of retrieved context**, which combined with a typical
user question (well under 100 tokens per §1.1/§1.2's real data) stays reasonably close to Eulen's
existing 800-input-token assumption, not dramatically above it.

**Observed, weakly sourced and flagged as such**: a recurring but uncredentialed claim that a
"typical Perplexity query uses approximately 600 input tokens and 400 output tokens" appears across
several pricing-comparison sites with no visible methodology or first-party citation
([cloudzero.com/blog/perplexity-api-pricing](https://www.cloudzero.com/blog/perplexity-api-pricing/)
and similar). **Included only as a loose directional cross-check** — it is broadly consistent with
the "compressed to ~600–1,000 tokens of context" inference above, not contradictory to it, but
carries materially less evidentiary weight than the first-party Perplexity research-blog figures.

### 4.3 A structural point specific to Eulen: not every message carries a RAG payload

**Inference, grounded directly in `AIMWARE_CONCEPT.md` §4.3**, which this document treats as an
authoritative primary source on Eulen's own architecture, not a benchmark to verify: Elicit is
explicitly **"invoked conditionally, only on turns a routing/classification step determines need
grounded retrieval. Conversational turns do not trigger it."** This means the RAG-context-inflation
risk identified in §4.2 does not apply uniformly to every credit-consuming message — it applies only
to the subset of turns the routing layer classifies as needing grounded retrieval. **This materially
bounds the practical impact of even a worst-case RAG-context estimate on the overall credit budget**:
if, say, only a third to a half of messages in a typical study session trigger Elicit (a plausible
range given §1.1's finding that only ~12% of general-chat traffic is factual-information/math-reasoning-shaped,
even accounting for Eulen's own traffic skewing more academic than WildChat/LMSYS's general
population), the blended average input-token cost across a session is pulled well back toward the
non-RAG baseline, not fully inflated to the RAG-worst-case on every single turn.

### 4.4 Synthesis — a realistic input-token estimate for Eulen

**Inference.** Combining §4.1's chunk-size/retrieval-count range, §4.2's first-party
compressed-context figure, and §4.3's conditional-invocation structure: a **realistic input-token
estimate for an Elicit-grounded Eulen turn specifically is roughly 700–1,200 tokens** (a short user
question, well under 100 tokens per Parts 1–2's real data, plus 600–1,000 tokens of
well-compressed retrieved context per §4.2's production figure) — **modestly above, but not wildly
above, the existing 800-token ASSUMED baseline**, provided Eulen's own retrieval pipeline compresses
retrieved passages the way Perplexity's does rather than feeding raw uncompressed source material.
**A genuine risk this document can identify but not resolve**: if Eulen's retrieval pipeline design
(not yet built — `AIMWARE_CONCEPT.md` §4.3/§4.4.4 fix the retrieval *structure*, not the
passage-handling specifics) does *not* include a comparable compression stage, input tokens on grounded turns could
run closer to the 4.1 uncompressed range (1,000s of tokens), which would matter far more for the
credit budget on those specific turns — this is a real, concrete engineering-design contingency, not
a resolved fact either way, and is surfaced here rather than assumed.

---

## Part 5 — Direct synthesis: does 731/1,624 hold up against realistic demand?

This section directly answers the brief's numbered scenarios, combining Parts 1–4. **Every number
below distinguishes a real citation (Observed, with its Part reference) from this document's own
extrapolation (Inference) — none of it should be read as more certain than that labeling states.**

### 5.1 Realistic tokens-per-message for Eulen's actual use case

**Inference, synthesizing Parts 1 and 4.** A realistic blended message costs somewhere in the
**900–1,300 total-token range**: real general-chat data (WildChat, LMSYS) puts an ordinary
non-grounded exchange at roughly 280–740 total tokens, well under Eulen's 1,500-token assumption; a
grounded (Elicit-triggered) exchange, per §4.4, runs higher at roughly 700–1,200 input tokens alone
plus a response, but only a subset of turns trigger grounding at all (§4.3). **Eulen's existing
1,500-token/credit baseline is therefore, if anything, a conservative (generous) assumption on
average, not a thin one** — the real risk is concentrated in the tail of grounded turns with poorly
compressed retrieval, not in the typical message.

### 5.2 Realistic messages-per-session, normal and heavy

**Inference, synthesizing Part 2 (no tutoring-product-specific figure exists, so this extrapolates
from the closest sourced analogs) and Part 3.** A **normal daily study session**, per §2.4's
45–70-minute real duration figure and a plausible 2–4-minute exchange cadence, runs approximately
**15–35 messages** — trivially inside a 731-credit window even at Medium-reasoning weighting (2.5×
credit cost, per `USAGE_LIMIT_RESEARCH.md` §3.3, would put 35 Medium messages at ~88 credits). A
**longer, moderate-to-heavy session** (something closer to 2–3 hours of genuinely sustained, focused
work, still well short of §3.1's sub-2% multi-hour-session tail) plausibly runs **60–120 messages**
at the same cadence — still comfortably inside 731 credits even entirely at Low-reasoning weighting,
and inside it at Medium-reasoning weighting up to roughly 290 messages (731 ÷ 2.5).

### 5.3 A realistic exam-night cram-session estimate

**Inference, synthesizing Parts 2, 3, and the OpenAI comparable specifically.** A genuine multi-hour
cram session (§3.1's sourced finding: this is real but rare, under 1.3% even among heavy users of a
stickier product category) sustained across, say, 3–5 hours at a realistic (not XiaoIce-extreme)
back-and-forth pace of roughly one exchange every 2–3 minutes — the same cadence used in §2.5 and
§5.2, since no source suggests cram-specific pacing differs qualitatively from normal-session
pacing, only duration does — yields approximately **60–150 messages** for a 3-hour cram stretch and
**100–250 messages** for a genuinely sustained full 5-hour cram window. **Cross-checked directly
against §3.3's OpenAI comparable**: OpenAI's own real-telemetry-informed rate-scaled 5-hour
equivalent (~250–270 messages) sits right at the top of this independently-derived range, which is a
meaningful convergence between two different methods (a duration-times-cadence extrapolation, and a
scaled real competitor rate limit) landing in the same place. **At entirely Low-reasoning weighting,
100–250 messages costs 100–250 credits — comfortably under 731.** The allowance only comes under
real pressure in this single-window scenario if the student leans heavily on Medium- or
High-reasoning mode: 250 messages at Medium (2.5×) costs 625 credits (still fits, barely); 250
messages at High (6×) costs 1,500 credits (would exceed 731 by roughly 2×). **This is the first
concrete point of genuine tightness this document can identify**: the 5-hour window is generously
sized against realistic Low-reasoning cram usage, but would bind against a cram session conducted
substantially in High-reasoning mode.

### 5.4 Several consecutive heavy-use days — the actual binding constraint

**Inference, and this is the most consequential finding of this document.** The 5-day bucket
(1,624 credits) is **not** five independent copies of the 5-hour bucket (731 credits) — the ratio is
**1,624 ÷ 731 ≈ 2.22×**, not 5×. `USAGE_FORECASTING_METHODOLOGY.md` Part 3.2/Part 5 already
established, from the independently-corroborated Quizlet/Google-Trends finding, that real
exam-period demand is not one isolated cram night but a **multi-day, sharply-ramping window** — the
"calm, calm, calm, panic" pattern climbing 128–141% over the 30 days before an exam, presumably
concentrating hardest in the final several days. **Applying §5.3's own 100–250-messages-per-heavy-session
estimate across even 3 heavy nights within a 5-day span** (a conservative reading of "exam week," not
an extreme one — most real exam periods this document's own sourced data describes involve more
than 3 heavy days) yields **300–750 credits at Low-reasoning weighting alone** — which fits under
1,624, but with materially less headroom than the single-window comparison in §5.3 suggested. **At
4–5 heavy nights within the 5-day window** (the more realistic reading of a genuine "finals week"
scenario, per the same Quizlet/campus-network sourced material), even entirely-Low-reasoning usage
at the lower end of §5.3's range (100 messages/night × 4–5 nights = 400–500 credits) still fits, but
at the upper end of that range (250 messages/night × 4–5 nights = 1,000–1,250 credits) it consumes
**62–77% of the entire 5-day bucket**, leaving little room for any Medium/High-reasoning usage,
non-cram usage earlier in the week, or a second consecutive exam period within the same rolling
5-day window (a real possibility for a student with back-to-back exams, which academic calendars
routinely produce). **This is where this document's evidence-grounded read locates the genuine
tightness in the proposed allowance — not the 5-hour window in isolation, which is generously sized
against every real comparable found in this pass, but the 5-day window under a multi-day,
Quizlet-timing-curve-consistent heavy-use pattern**, especially if any material share of that usage
runs at Medium or High reasoning rather than Low.

### 5.5 Direct verdict

**Sufficient, with one identified point of genuine tightness, not an inadequate allowance overall.**
Every real comparable this research pass could find — two large real-traffic conversation-log
datasets (WildChat, LMSYS-Chat-1M), a controlled tutoring-specific study (LearnLM), a smaller
tutoring-mode study (Chrysalis), and, most significantly, a directly comparable real competitor's
own telemetry-informed rate limit (OpenAI ChatGPT Plus) — converges on the same directional
conclusion: **the 731-credit/5-hour window is generously, not thinly, sized against realistic Low-
and even Medium-reasoning usage, including a realistic (non-extreme) reading of an intensive
exam-night cram session.** The **1,624-credit/5-day window is the allowance's actual soft spot**:
its ratio to the 5-hour window (2.22×, not 5×) means it does not simply grant five independent heavy
days, and a genuinely sustained multi-day exam-period usage pattern — which
`USAGE_FORECASTING_METHODOLOGY.md`'s own sourced Quizlet/Google-Trends timing curve says is the
realistic shape of exam-period demand, not a one-off spike — could plausibly consume 60–80% of the
5-day bucket under upper-range assumptions, before accounting for any Medium/High-reasoning usage or
a second exam clustered in the same window. **This document's own recommendation, stated as
Inference rather than a resolved fact**: if the founders want to stress-test this specific number
further before launch, the 5-day/5-hour *ratio* (currently 2.22×) is the more productive lever to
re-examine than either absolute number in isolation — a ratio closer to 3–3.5× (still well short of
5×, since realistic multi-day cram usage per §5.4 is not five independent maximal days) would absorb
more of the §5.4 upper-range multi-day scenario while still reflecting that not every day in a 5-day
window is used at cram intensity.

---

## Sources

- `USAGE_FORECASTING_METHODOLOGY.md` and `USAGE_LIMIT_RESEARCH.md` (this repository) — the
  NBER/OpenAI population-average message-count figures, the Quizlet/Google-Trends exam-timing
  curve, the credit-weighting formula and ASSUMED 1,500-token baseline this document evaluates
  against
- WildChat — [arxiv.org/html/2405.01470](https://arxiv.org/html/2405.01470) (ICLR 2024; real
  ChatGPT-equivalent conversation logs)
- LMSYS-Chat-1M —
  [ar5iv.labs.arxiv.org/html/2309.11998](https://ar5iv.labs.arxiv.org/html/2309.11998) (ICLR 2024;
  real Chatbot Arena conversation logs)
- LearnLM — [arxiv.org/html/2412.16429v1](https://arxiv.org/html/2412.16429v1) (Google DeepMind,
  controlled tutoring-scenario evaluation)
- Chrysalis — [arxiv.org/html/2510.05271](https://arxiv.org/html/2510.05271) (small controlled
  AI-tutoring-vs-teaching-mode study)
- ThoughtTrace — [arxiv.org/abs/2605.20087](https://arxiv.org/abs/2605.20087) (turn-count finding
  used; token-length figures explicitly not used, unverifiable on direct fetch)
- Khan Academy/Khanmigo —
  [aiforcause.org/stories/khanmigo-ai-tutor](https://aiforcause.org/stories/khanmigo-ai-tutor);
  [edtechinnovationhub.com](https://www.edtechinnovationhub.com/news/only-15-percent-of-students-with-access-to-khanmigo-actually-use-it-khan-academy-admits)
- Duolingo Max —
  [beginnersinai.org/duolingo-max-explained](https://beginnersinai.org/duolingo-max-explained/)
- Photomath —
  [researchgate.net/publication/379420180](https://www.researchgate.net/publication/379420180_Utilization_of_Photomath_Among_Grade_7_Junior_High_School_Students)
- Chegg —
  [businessofapps.com/data/chegg-statistics](https://www.businessofapps.com/data/chegg-statistics/)
- Harvard AI-tutoring physics pre-print —
  [researchsquare.com/article/rs-4243877/v1](https://www.researchsquare.com/article/rs-4243877/v1),
  via
  [drphilippahardman.substack.com/p/ai-tutors-double-rates-of-learning](https://drphilippahardman.substack.com/p/ai-tutors-double-rates-of-learning)
- Companion chatbot session-duration study — arXiv 2410.21596 (fetch-verification caveat stated in
  §3.1)
- XiaoIce — [arxiv.org/pdf/1812.08989](https://arxiv.org/pdf/1812.08989)
- ChatGPT rolling-window rate limits —
  [northflank.com/blog/chatgpt-usage-limits-free-plus-enterprise](https://northflank.com/blog/chatgpt-usage-limits-free-plus-enterprise);
  [glbgpt.com/hub/chatgpt-plus-limits-explained](https://www.glbgpt.com/hub/chatgpt-plus-limits-explained-what-users-need-to-know-in-2025/);
  [customgpt.ai/chatgpt-plus-limits-2026](https://customgpt.ai/chatgpt-plus-limits-2026/)
- Reddit power-user anecdote (flagged, not relied upon) —
  [aitooldiscovery.com/guides/chatgpt-pro-reddit](https://www.aitooldiscovery.com/guides/chatgpt-pro-reddit)
- RAG chunk-size practice —
  [machinelearningplus.com/gen-ai/optimizing-rag-chunk-size](https://machinelearningplus.com/gen-ai/optimizing-rag-chunk-size-your-definitive-guide-to-better-retrieval-accuracy/);
  [milvus.io/ai-quick-reference/what-is-the-optimal-chunk-size-for-rag-applications](https://milvus.io/ai-quick-reference/what-is-the-optimal-chunk-size-for-rag-applications)
- Perplexity production RAG compression (first-party) —
  [research.perplexity.ai/articles/query-aware-context-compression-for-better-snippets](https://research.perplexity.ai/articles/query-aware-context-compression-for-better-snippets)
- Perplexity token-per-query estimate (weakly sourced, flagged) —
  [cloudzero.com/blog/perplexity-api-pricing](https://www.cloudzero.com/blog/perplexity-api-pricing/)
- Token-to-word conversion ratio —
  [uintent.com/case-studies-und-blog/everything-you-need-to-know-about-token-chatgpt](https://www.uintent.com/case-studies-und-blog/everything-you-need-to-know-about-token-chatgpt)
- Explicitly excluded, unsourced figures (named so they are not silently rediscovered) —
  [costlens.dev/blog/openai-vs-anthropic-cost-comparison](https://costlens.dev/blog/openai-vs-anthropic-cost-comparison)
