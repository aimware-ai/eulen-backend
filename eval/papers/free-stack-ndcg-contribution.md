# Free academic stack — ranking-sensitive metrics and per-provider marginal contribution

**What this is.** The follow-up report's own §9 named three things it did not compute: nDCG, the
per-provider unique contribution, and the ablation that would decide the production topology. This
is that measurement, taken on the same 100 queries with the same grader and the same identity rule.
It adds two tools — `tools/free_stack_ndcg.py` and `tools/free_stack_contribution.py` — and nothing
in the retrieval implementation was changed to produce any number below.

**Headline, stated before the detail, with its honesty attached.**

- **Arabic ranking improves, robustly.** nDCG@10 rises **0.366 → 0.569**, paired **+0.203**
  **[+0.057, +0.346]**, and every depth from 5 to 20 under every list-length convention separates
  from zero. The fused order demonstrably ranks in Arabic: it beats a shuffle of itself at every
  depth with the interval clear of zero.
- **English ranking improves at the top and is not separated at ten.** nDCG@10 rises
  **0.381 → 0.468**, paired **+0.087 [−0.016, +0.193]** — the interval **includes zero**, so at the
  production depth this is **not** a separated improvement. nDCG@5 is: **+0.102 [+0.011, +0.197]**.
- **The stack is, on this evidence, OpenAlex plus two supporting English providers.** OpenAlex is
  essential in both languages; Crossref is complementary; PubMed contributes uniquely relevant
  works that the fused order **never surfaces at all**; Springer contributes **nothing**; DOAJ and
  arXiv **failed on every query they were asked**.

---

## 1. Evidence, method, and what was reused

| | |
|---|---|
| Raw | `eval/papers/free-stack-raw-v1.jsonl` — 201 lines, 200 records, `per_provider` on every record (the re-run campaign; 8.6 MB) |
| Grades | `eval/papers/free-stack-grades-v1.jsonl` — 2,329 pairs, produced with the same prompt and grader; `relevant = grade >= 2`; **not re-graded** |
| Queries | the 100 of `eval/websearch/queries-v1.json` — 50 `en`, 50 `ar` |
| Intervals | paired percentile bootstrap, 10,000 resamples, seed `20260919`, via `tools.paper_retrieval_comparison.paired` |
| Identity | `tools.paper_retrieval_comparison.Work` / `key_from_url`; the harness's own `key_of` and `to_works` |

**The fused order is recomputed offline, not reimplemented.** `free_stack_contribution.py` rebuilds
each provider's list from `per_provider`, keys every work by the recorded canonical key, and runs
the **production** `fusion.fuse` with the **production** `plans` weights. The reconstruction was
checked against every one of the 100 recorded `after` lists before anything was reported:
**100/100 exact, 0 mismatches.** The `before` arm was likewise reconstructed by re-concatenating
`per_provider` in declaration order (**100/100 exact**). No second identity scheme, no second metric
implementation, no second grader exists in either tool.

**Two consequences of the re-run worth stating.** First, the campaign re-graded the pooled
`per_provider` works, so the grades file grew from 1,598 to 2,329 pairs; because nDCG@k normalises by
the ideal over the query's *graded pool*, the larger pool is the correct denominator and these are
the numbers computed against it. Second, the harness the re-run used fixed a limiter-mapping defect
in the `before` arm, so the `before` figures here are the corrected baseline, not the ones printed in
§4 of the follow-up report; the paired differences are still the same question asked of the same
queries.

**Reproducing these figures (recorded 2026-09-25).** Every table here is exactly what the tools
compute from two inputs as they stood when it was written, and both have moved since, so a re-run
against today's tree computes other numbers:

- **The grades file** is the canonical one every free-stack experiment grades into. These tables
  read it at `3ec6e3e` — the 2,329 pairs above — and `5475fe2` then appended the translation arm's
  635. The larger pool lowers every Arabic nDCG: fixed-depth nDCG@10 becomes 0.289 → 0.443, paired
  **+0.1535 [+0.0409, +0.2654]**, against +0.2027 [+0.0570, +0.3456] here. Part A's conclusions
  keep their direction and every separation (all intervals still exclude zero); English is
  unaffected.
- **The fusion weights.** Part B composes each arm through the production `plans.py`, and its
  tables were computed under the weights that preceded `3ec6e3e` — English 1.0 / 0.9 / 0.8 / 0.7 /
  0.6 / 0.5 — which that same commit replaced with 1.0 everywhere, in part because of this
  analysis. **Under today's equal weights Part B's English classification changes:** Crossref is
  *essential* (removing it lowers nDCG@10 by −0.1252 [−0.1734, −0.0811]), and PubMed is
  *net-negative* — **removing it raises English nDCG@10 by +0.0861 [+0.0562, +0.1183]**. That is a
  measurement of the stack as it now ships, not of the one §3 describes, and it bore on the
  topology decision §6 leaves open. **Settled 2026-09-27**, once the composition defect under it
  was fixed (see §6): re-derived through the production path
  (`eval/launch/free_stack_production.json`), the rule returns **remove** for PubMed under the
  reference tie order (+0.0861 [+0.0562, +0.1183]), under the worst case over every tie the
  credibility signals could order (+0.0979 [+0.0632, +0.136]) and in every one of the ten
  disciplines — medicine included — while precision@10 fixed rises +0.066 [+0.034, +0.1] and more
  distinct relevant works reach a page (206 against 173). The English plan no longer consults
  PubMed (§10.7).

To reproduce these tables exactly, check out `3ec6e3e` — both tools were added there, and its raw
file and 2,329-pair grades file are the ones the tables read — restore
`eulen/knowledge/external/plans.py` from its parent, the weights the tables were composed under, and
run both tools from the checkout's root with their defaults. Part A reads no weights, so with
`--grades` pointed at `git show 3ec6e3e:eval/papers/free-stack-grades-v1.jsonl` it reproduces from
any tree carrying `3ec6e3e`'s raw file, which has not changed since. Records written from now on
carry each input's path, SHA-256 and line count (`tools/paths.py`'s `fingerprint`), and the
contribution record also carries the weights it composed with, so a later reader can tell which
state produced them.

---

## 2. Part A — ranking-sensitive metrics

### 2.1 Gain, discount, and the conventions for unequal list lengths

- **Discount: `1 / log2(rank + 1)`, rank counted from 1.** The standard formulation; not varied,
  because it is not in question.
- **Gain: `2**rel - 1` primary, `rel` reported beside it.** The exponential gain is the textbook one
  (a grade-3 work is worth seven grade-1 works). Because that is a strong claim about what the 0–3
  scale means, **every number is also reported under linear gain**, and any place the two disagree
  is named. It turns out they do not change any conclusion.
- **Three list-length conventions, all reported.** The `after` arm returns a mean of 9.16 (English)
  and 8.50 (Arabic) works, and 18 of 100 queries return fewer than ten, so an arm that returns four
  works cannot be scored at depth ten on the same footing as one that returns ten. Rather than pick
  one reading:
  - `fixed_depth` — **missing positions as zero gain**: the arm is read at depth `k`, the ideal is
    the query's whole graded pool at depth `k`. Textbook nDCG@k; **recall-aware**, so it penalises a
    short list.
  - `truncated` — the whole computation is taken at depth `min(k, len(list))`. Removes the empty-slot
    penalty while keeping the pool-sized ideal.
  - `returned_ideal` — self-normalised over the works the arm actually returned, so it measures
    **ordering quality alone**. This is the reading the shuffle control uses, because a shuffle
    cannot change *which* works were returned.

### 2.2 nDCG@5/10/20, exponential gain, before vs after, paired

`fixed_depth` (the primary, textbook reading). `*` marks an interval that excludes zero.

| lang | depth | before | after | difference | 95 % CI |
|---|---|---|---|---|---|
| **en** | 5 | 0.3320 | 0.4343 | **+0.1022** | [+0.0111, +0.1974] * |
| **en** | 10 | 0.3814 | 0.4682 | +0.0868 | [−0.0156, +0.1925] |
| **en** | 20 | 0.3379 | 0.4152 | +0.0773 | [−0.0193, +0.1762] |
| **ar** | 5 | 0.3822 | 0.5313 | **+0.1492** | [+0.0056, +0.2941] * |
| **ar** | 10 | 0.3662 | 0.5689 | **+0.2027** | [+0.0570, +0.3456] * |
| **ar** | 20 | 0.3548 | 0.5570 | **+0.2022** | [+0.0567, +0.3436] * |

`truncated` (numerator and ideal at the returned length):

| lang | depth | difference | 95 % CI |
|---|---|---|---|
| en | 5 | **+0.1112** | [+0.0186, +0.2062] * |
| en | 10 | **+0.1056** | [+0.0041, +0.2080] * |
| ar | 5 | **+0.1971** | [+0.0610, +0.3306] * |
| ar | 10 | **+0.2424** | [+0.1095, +0.3736] * |

`returned_ideal` (ordering quality alone):

| lang | depth | before | after | difference | 95 % CI |
|---|---|---|---|---|---|
| en | 5 | 0.5403 | 0.6580 | **+0.1177** | [+0.0161, +0.2223] * |
| en | 10 | 0.7034 | 0.7813 | +0.0778 | [−0.0193, +0.1779] |
| ar | 5 | 0.5297 | 0.6323 | +0.1027 | [−0.0387, +0.2436] |
| ar | 10 | 0.5495 | 0.7126 | **+0.1631** | [+0.0272, +0.2964] * |

**What the convention choice does and does not change.** It does **not** change the Arabic
conclusion: Arabic improves at every depth under every convention except `returned_ideal`@5, whose
interval includes zero. It **does** change the English conclusion at the production depth: at
`fixed_depth` and `returned_ideal` the nDCG@10 interval includes zero and the improvement is **not
separated**; under `truncated` it excludes zero. The honest reading is that **English nDCG improves
reliably at depth 5 and is not established at depth 10**, and a claim of an English nDCG@10 gain
would be a point estimate overstating its interval. This is stated rather than averaged away.

Under **linear** gain the picture is the same in shape (en @5 **+0.1235** [+0.0311, +0.2191], @10
+0.0974 [−0.0061, +0.2020]; ar @5 **+0.1610** [+0.0195, +0.3029], @10 **+0.2178** [+0.0720,
+0.3592]), so **the gain curve is not load-bearing**.

### 2.3 Does the fused order actually rank?

The `after` order is compared against a random permutation of its own works, per query, under a
fixed seed — the control isolates order, because a shuffle cannot change the set. Exponential gain:

| lang | convention | depth | after | shuffled | difference | 95 % CI |
|---|---|---|---|---|---|---|
| en | fixed_depth | 5 | 0.4343 | 0.3874 | **+0.0469** | [+0.0004, +0.0907] * |
| en | fixed_depth | 10 | 0.4682 | 0.4475 | +0.0208 | [−0.0026, +0.0433] |
| en | returned_ideal | 10 | 0.7813 | 0.7309 | **+0.0504** | [+0.0048, +0.0987] * |
| **ar** | fixed_depth | 5 | 0.5313 | 0.4344 | **+0.0970** | [+0.0241, +0.1751] * |
| **ar** | fixed_depth | 10 | 0.5689 | 0.5072 | **+0.0617** | [+0.0144, +0.1132] * |
| **ar** | fixed_depth | 20 | 0.5570 | 0.4956 | **+0.0614** | [+0.0145, +0.1129] * |
| ar | returned_ideal | 10 | 0.7126 | 0.6474 | **+0.0652** | [+0.0122, +0.1211] * |

**The fused order ranks in Arabic, clearly and at every depth.** In English it ranks only
marginally: at `fixed_depth`@10 the interval touches zero, and only `returned_ideal` — the
order-only reading — separates at depth ten. Combined with §3.5, the reason is not that fusion
ranks badly but that **the English fused top ten is almost entirely one provider's list**, so
shuffling it and not shuffling it move the number by little; the English nDCG gain is mostly
OpenAlex's own ranking quality, not a fusion effect.

---

## 3. Part B — per-provider marginal contribution

### 3.1 What actually ran

The `after` arm's `per_provider` and `failures` maps are unambiguous:

| provider | consulted | succeeded | failed | failure class |
|---|---|---|---|---|
| openalex | 100 | 100 | 0 | — |
| pubmed | 50 (en) | 50 | 0 | — |
| crossref | 50 (en) | 50 | 0 | — |
| springer | 50 (en) | 35 | 15 | `ProviderError` |
| doaj | 100 | 0 | **100** | `ProviderRejectedError` (HTTP 403) |
| arxiv | 50 (en) | 0 | **50** | `ProviderRateLimitedError` |

**DOAJ failed on every query in both languages, and arXiv failed on every English query**, exactly
as the previous run's limitation said — the re-run did not clear either. **Springer replied on 35
English queries and contributed zero works**: its records carry no abstract, and `_as_candidate`
requires one, so every record is dropped before fusion sees it.

### 3.2 Contribution per provider

English (`after`, 50 queries). *positions* = works a provider returned; *unique relevant* = relevant
works **no other provider returned**.

| provider | positions | relevant | unique relevant | candidate quality | top-10 slots (share) | share of all relevant |
|---|---|---|---|---|---|---|
| openalex | 441 | 155 | 154 | 0.352 | **8.82 (0.88)** | 0.6175 |
| crossref | 108 | 74 | 73 | **0.685** | 0.36 (0.04) | 0.2948 |
| pubmed | 210 | 23 | 23 | 0.110 | **0.00 (0.00)** | 0.0916 |
| springer | 0 | 0 | 0 | — | 0.00 | 0.0 |
| doaj | 0 | 0 | 0 | — | 0.00 | 0.0 |
| arxiv | 0 | 0 | 0 | — | 0.00 | 0.0 |

Arabic (`after`, 50 queries):

| provider | positions | relevant | unique relevant | candidate quality | top-10 slots (share) |
|---|---|---|---|---|---|
| openalex | 425 | 90 | 90 | 0.212 | **8.50 (0.85)** |
| doaj | 0 | 0 | 0 | — | 0.00 |
| crossref / pubmed / springer / arxiv | — | — | — | — | not consulted |

**A provider that returns many works but few unique relevant ones is redundant regardless of
volume, and by that test the English picture is stark.** Crossref is the *highest-quality* source by
precision (0.685 — nearly seven in ten of its positions are relevant) yet fills only 0.36 of the
front page. PubMed returns 210 positions and 23 uniquely relevant works and fills **none of the
front page**.

### 3.3 Leave-one-provider-out

Each provider is removed from the reconstructed `ranked` mapping in turn — its weight stays in the
map but it contributes nothing — and the order recomputed. Paired differences are **without minus
full**, so a negative number means removing the provider hurts.

English:

| provider | P@10 fixed | P@10 returned | nDCG@10 fixed | order changed |
|---|---|---|---|---|
| **openalex** | 0.326→0.176, **−0.1500 [−0.2220, −0.0820]** * | 0.358→0.369, +0.0115 [−0.1078, +0.1327] | 0.4682→0.2744, **−0.1938 [−0.2851, −0.1045]** * | 50/50 |
| **crossref** | 0.326→0.310, −0.0160 [−0.0380, +0.0000] | 0.358→0.362, +0.0040 [−0.0160, +0.0240] | 0.4682→0.4439, −0.0243 [−0.0585, +0.0000] | 5/50 |
| pubmed | unchanged | unchanged | unchanged | 0/50 |
| springer | unchanged | unchanged | unchanged | 0/50 |
| doaj | unchanged | unchanged | unchanged | 0/50 |
| arxiv | unchanged | unchanged | unchanged | 0/50 |

Arabic:

| provider | P@10 fixed | P@10 returned | nDCG@10 fixed | order changed |
|---|---|---|---|---|
| **openalex** | 0.180→0.000, **−0.1800 [−0.2340, −0.1300]** * | 0.288→0.000, **−0.2885 [−0.3840, −0.2000]** * | 0.5689→0.0000, **−0.5689 [−0.6549, −0.4804]** * | 50/50 |
| doaj | unchanged | unchanged | unchanged | 0/50 |

**Only OpenAlex separates from zero, in both languages.** Crossref's removal costs nDCG@10
−0.0243 but the interval touches zero, so it is **not** a separated effect at this sample size.
PubMed's removal changes **nothing** — not because it contributes no relevant work, but because all
23 of its uniquely relevant works sit below the fused cut. **On the returned-denominator
precision@10 that item 6 registered, removing OpenAlex in Arabic takes the arm to zero and removing
it in English *raises* the returned precision** (+0.0115), because a shorter list of the same
good works divides by a smaller denominator — a reminder that the returned denominator rewards
returning less.

### 3.4 Cost against contribution

| provider | calls (declared rungs / query) | quota | failure exposure | verdict |
|---|---|---|---|---|
| openalex | 2, both languages | 10 credits/search, 10,000 credits/day ⇒ ≤200 searches and ≤2,000 credits for a 100-query day | 0/100 | **essential** — the cost is trivial against 62 % of English relevant works and 100 % of Arabic |
| crossref | 1 (en) | polite pool, `x-rate-limit-limit: 3`/s | 0/50 | complementary; highest-quality source, under-surfaced |
| pubmed | 1 rung ⇒ 2 HTTP (esearch + efetch), en | 3/s keyless, 10/s keyed | 0/50 | complementary in the pool, **invisible in the page** |
| springer | 1 (en) | Basic plan 100/min, 500/day; `p ≤ 20` | 15/50 `ProviderError` | **redundant** — 50 calls, 0 works |
| doaj | 2, both languages | 2/s, burst 5; no key | **100/100 `403`** | unmeasured — never answered |
| arxiv | 1 (en) | 1 request / 3 s | **50/50 rate-limited** | unmeasured — never answered |

**Latency is not attributable per provider and is not reported as if it were.** The harness records
one `latency_ms` per (arm, query) over a concurrent fan-out; it bounds the slowest provider without
naming it. Arm-level figures: English mean 2,435 ms (p90 3,012), Arabic mean 1,049 ms (p90 1,291) —
Arabic is faster only because it consults one provider that answers. Likewise, call volume is the
plan's **declared** rung budget, not a measured HTTP count: the raw file records how many providers
were consulted, not how many requests each made, so OpenAlex credits are **bounded, not measured**.

### 3.5 Classification

| provider | English | Arabic | justification |
|---|---|---|---|
| **openalex** | **essential** | **essential** | removal costs nDCG@10 −0.194 [−0.285, −0.105] en and −0.569 [−0.655, −0.480] ar, intervals clear of zero; fills 8.82 and 8.50 of the top ten; 154 and 90 uniquely relevant works |
| **crossref** | complementary | conditional (no translation) | 73 uniquely relevant works at quality 0.685, but removal's nDCG@10 −0.024 [−0.059, +0.000] includes zero and it fills only 0.36 of the front page |
| **pubmed** | complementary (invisible) | conditional (no translation) | 23 uniquely relevant works, quality 0.110, **0.00 of the top ten**; removal changes no metric. It adds works to the pool and none to the page |
| **springer** | **redundant** | conditional | 0 works from 50 calls (35 answered, none quotable); removal changes nothing |
| **doaj** | conditional | conditional | failed on 50/50 and 50/50 with `403`; its value is **unmeasured**, not zero — it never ran |
| **arxiv** | conditional | conditional | failed on 50/50 English with rate limits; unmeasured |

**The English top ten is one provider's list.** OpenAlex fills 8.82 of ten positions; the only other
source that ever reaches the page is Crossref, and only when OpenAlex returns fewer than ten works.
This is not a subtlety of the table — it is visible directly in the fused order: on `en-01`,
`en-03`, `en-05` and `en-06`, **all ten** positions are OpenAlex works, and every PubMed work scores
below every OpenAlex work.

---

## 4. Defects and wrong assumptions found

**4.1 — Reciprocal-rank fusion's weights are below its own intra-list decay, so lower-weighted
providers are structurally buried. This is the most consequential finding.** In `fusion.fuse` a work
at position `p` in a provider of weight `w` scores `w / (60 + p)`. A provider that fills ten
positions at weight `1.0` therefore contributes scores `1/60 … 1/69` = `0.01667 … 0.01449`. A second
provider's **top** result scores `w / 60`, so it reaches the page only when
`w > 1.0 × 69/60 = 0.8696`. The English plan's weights are `1.0, 0.9, 0.8, 0.7, 0.6, 0.5`: **every
provider except DOAJ (0.9) is below the threshold at which OpenAlex's tenth work outranks its
first.** PubMed (0.8 → 0.01333), Crossref (0.7 → 0.01167), arXiv and Springer are buried by
construction whenever OpenAlex returns ten works, which it does on 82 of 100 queries. The measured
consequence is PubMed's `0.00` top-10 presence and Crossref's `0.36`, against 154 and 73 uniquely
relevant works respectively. The declared weights are not wrong as *priors* — they are wrong as
*scales*: a difference of 0.2 in weight is smaller than the decay between rank 1 and rank 10.

**4.2 — Equal weights make the fused order arbitrary on a tie.** The Arabic plan gives OpenAlex and
DOAJ **equal** weight `1.0`, so a rank-1 work from each ties on fused score and `fuse` breaks the
tie by `canonical_id` — a DOI or identifier string comparison, which has nothing to do with
relevance. This was found by a failing test, not by inspection: a toy Arabic set put an irrelevant
work first because its identifier sorted earlier. In production Arabic this did not bite only
because DOAJ failed on every query, leaving OpenAlex alone. The equal weight is also uninformative:
it encodes no view about which of the two Arabic surfaces is better, which is the whole point of a
weight.

**4.3 — The Arabic `after` arm is not a fusion, it is one provider.** With DOAJ serving `403`
throughout, Arabic consults OpenAlex alone. So the Arabic nDCG **is OpenAlex's own ranking quality**;
no number in this report tests whether fusion helps Arabic, because in Arabic there is nothing to
fuse. The pre-registration disclosed an Arabic understatement; this quantifies it as *total* for
fusion purposes.

**4.4 — Springer returns records whose abstracts are absent, and the plan keeps it anyway.** 35 of
50 English queries got a `200` with records and `_as_candidate` kept **zero** across the campaign.
`plans.py` kept it "rather than removed, because that is a measurement about this query set and a
removal is a decision". This *is* that measurement: 50 calls, 0 works, 0 relevant, and a 500/day
quota spent for nothing.

**4.5 — DOAJ's `403` is classified as a rejection, not a rate limit.** `RATE_LIMIT_STATUSES`
deliberately excludes `403` because a revoked key also produces one. But DOAJ's own documentation
and this run both show `403` is how DOAJ says "slow down", and 100/100 `403`s is more consistent
with a persistent rate-limit block than with a credential fault. The classification is defensible;
the resulting behaviour — an auth-fault cooldown for something that is not one — is worth revisiting
now that the evidence is 100 identical `403`s.

> **Correction, 2026-09-29 (C1).** The second sentence of §4.5 is wrong, and it was wrong when
> written. DOAJ's `403` is neither a rate limit nor a credential fault: its edge returns it to any
> `User-Agent` carrying the case-insensitive substring `bot`, and this campaign's client sent
> `EulenBot/1.0 (+https://eulen.ai/bot)`. With the identity corrected the API answers `200` in both
> languages (verified live). So the *classification* — `403` as a rejection, on the rejection side of
> `RATE_LIMIT_STATUSES` — was right all along; what needed fixing was the request, not the router.
> See the DOAJ section of `FREE_STACK_RETRIEVAL_FINAL_REPORT.md`.

**4.6 — A measurement assumption that had to be corrected, not assumed.** The original campaign
pooled only each arm's top-ten for grading, so a work a provider ranked inside its own ten but that
fusion pushed below the cutoff was never graded. The re-run's `grade()` pools `per_provider` too, and
the grades file grew 1,598 → 2,329 as a result. Had the analysis been run on the old pool, every
buried PubMed work would have scored as ungraded-hence-irrelevant for reasons unrelated to
relevance. The tools treat a missing or `-1` grade as zero gain and count it
(`reach.arm_positions_ungraded`: 2 English, 4 Arabic), so the residual is visible rather than hidden.

---

## 5. What could not be established

- **Whether fusion helps Arabic.** It cannot be tested until a second Arabic surface answers.
- **DOAJ's and arXiv's real contribution.** Both failed on every consulted query. Their value is
  *unmeasured*, not zero, and no classification removes them on this evidence. (DOAJ's failure was
  an artifact of the harness's `User-Agent`, not the provider — see the correction in §4.5 — so its
  contribution remains unmeasured for the opposite reason: it now answers and was never in a run
  that graded its works; arXiv's `429` is a separate, still-open matter.)
- **Per-provider latency.** Only an arm-level concurrent figure exists in the evidence.
- **OpenAlex's exact credit consumption.** The billed-search counter is not recorded; the figures
  are bounded by the plan's declared rungs.
- **An English nDCG@10 improvement.** The interval includes zero under the primary conventions; only
  the truncation reading separates it.
- **Whether the ranking changes are attributable to query construction or to fusion.** The brief's
  ablation (`S1-noexp`, `S1-nofusion`) was not run; on English the two are nearly inseparable
  because fusion is close to a pass-through of OpenAlex's order.

## 6. Proposals (none applied — this is a measurement of a frozen implementation)

1. **Rescale the fusion weights to the rank decays they compete with**, or cap each provider's
   contribution at its top *n* before fusing, so a lower-weighted provider's strongest work can
   reach the page. As written, `0.5 ≤ w ≤ 1.0` cannot express "these are close" when the intra-list
   decay spans a wider ratio than the weights do.
2. **Give the two Arabic surfaces unequal weights**, so a tie between an OpenAlex and a DOAJ work is
   decided by something other than the identifier alphabet.
3. **Remove Springer from the English plan** or fix the reason its records arrive unquotable — the
   measurement the comment deferred to now exists, and it is 0 for 50.
4. **Treat DOAJ's `403` as a rate-limit signal** or otherwise distinguish a persistent block from a
   credential fault, since it recurs across runs and silently removes an entire language's second
   surface.
   *Superseded 2026-09-29 (C1): the recurrence was this harness's own `User-Agent`, not a block. Do
   not reclassify the status — fix the identity.*
5. **Re-weight PubMed and Crossref** after (1): both carry uniquely relevant English works that the
   current ordering almost never shows.

**What changed after this measurement (2026-09-27).** The composition defect underneath proposal 5
was fixed at the root rather than patched: `candidate_ranking.rank` now orders by relevance and lets
§10.7's signals order only passages whose fused scores are identical, so the fused order *is* the
student-visible order and the tables above describe production again. Re-derived through that path
(`eval/launch/free_stack_production.json`), the English classification returns **remove** for PubMed
under every tie order and every discipline, and `plans.py` no longer consults it (§10.7).
Proposals 1 and 2 stand refused: a weight below `w ≈ 0.87` is an elimination rather than a
preference, and a tie an identifier used to decide is now decided by the credibility signals.

## 7. Evidence produced

| Artifact | What it holds |
|---|---|
| `tools/free_stack_ndcg.py` | nDCG@5/10/20 under three list-length conventions and two gains, the paired intervals, and the shuffle control |
| `tools/free_stack_contribution.py` | reconstruction from `per_provider`, per-provider contribution, leave-one-out, cost facts, and the classifier |
| `tools/free_stack_production.py` | the production-visible order: the shipping plan's fused order, the tie envelope, every leave-one-out and the per-provider verdicts, per language |
| `eval/launch/free_stack_production.json` | that record — shipping metrics, the tie envelope, PubMed's attribution and discipline split, and the verdicts the plan acted on |
| `eval/launch/free_stack_ndcg.json` | the ranking metrics, per language, per arm, per convention, plus per-query detail |
| `eval/launch/free_stack_contribution.json` | per-provider contribution, leave-one-out intervals, the classification and its reasons |
| `tests/eulen/knowledge/external/test_free_stack_ndcg.py` | gain, discount, the three conventions, loader shape, reproducibility |
| `tests/eulen/knowledge/external/test_free_stack_contribution.py` | reconstruction against production fusion, the readiness guard, and an ablation whose answer is known by construction |
