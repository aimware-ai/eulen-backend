# Re-opening the retrieval plan: CORE, Semantic Scholar, and what the plan cannot yet see — pre-registration

**Status: frozen 2026-10-01, before any score of a CORE or Semantic Scholar list was computed and before any
question of the confirmation set (`eval/websearch/queries-v3.json`) was given to a provider.** Everything
below §12 is append-only.

This work continues `FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md` (C4 close-out), whose decision was plan
**A4** (OpenAlex and Crossref asked in English for every question, plus OpenAlex asked in Arabic for an Arabic
one). It does not assume A4 is right. It asks the question again from the evidence, with two more candidate
sources, a sealed set of questions A4 was not chosen on, and a rule that lets A4 lose.

## 1. The principles that bind the design

1. **The student's language must not constrain the retrieval language or the source language.** The plan is
   one table for every question language; an Arabic question may add sources that read Arabic, never drop
   sources that read English.
2. **No provider is sacred.** A provider is in the plan because it earns its place against the others on the
   evidence, and leaves when it is inferior, unreliable, slow, redundant or fragile.
3. **One language is not improved by silently degrading the other.** The plan is chosen *jointly*, and each
   language is held to a no-regret bound against the best plan for that language (§8).
4. **A4 must be allowed to lose.** It is one configuration in the family (§5) scored by the same rule as the
   others; it wins only by the rule.
5. Evidence is reproducible and append-only: versioned query sets, recorded lists, committed grades,
   fingerprints, and deviations logged rather than edited in.

## 2. What the evidence already says about where the plan loses

`tools/free_stack_blindspots.py` (zero cost, from the 7 826 + close-out grades; `eval/launch/free-stack-v2/
blindspots-heldout.json`, reproduced byte for byte by a test) decomposes A4's fused page on the held-out set:

| nDCG@10, fused page | English (n = 100) | Arabic (n = 100) |
|---|---|---|
| A4's page | 0.539 | 0.437 |
| ceiling if A4's own sources were ranked perfectly | 0.865 | 0.889 |
| ceiling if *every recorded source* were ranked perfectly | 0.896 | 0.938 |

So on the pooled evidence **almost all of the headroom is in ranking, not in sources**: adding every source
ever recorded raises the ceiling by 0.03 (English) to 0.05 (Arabic), while ranking what A4 already retrieves
is worth 0.33 and 0.45 on the fused page. The reranker closes part of that (A4 reaches 0.72 / 0.66 on the
reranked page) and the rest is open. The bias is stated: a relevant work ranked below tenth in every list was
never graded, which flatters every source alike and so flatters "sources cannot help" most.

For Arabic questions, 697 of the 1 955 relevant works any source returned are written in Arabic (36 %).
OpenAlex's Arabic call returned 619 of them, DOAJ's 119; the lists asked in English returned 4 between them. On A4's page,
Arabic-text works are 34 % of the slots and are relevant less often (38 %) than English-text ones (50 %).

What follows from it, and what is therefore tested:

* A source can only help if it finds relevant works the present ones do not — chiefly Arabic-language ones —
  and the pool says how much room there is: little. **CORE and Semantic Scholar are measured, not assumed.**
* The larger lever is ranking depth: the reranker sees the first 40 fused works, which contain 1 320 of the
  1 619 relevant works A4's sources returned for Arabic questions (82 %) and 1 375 of 1 395 for English
  (99 %). **The shortlist depth is tested (§10).**
* Reranker model choice is the other ranking lever. It is outside this design (it changes cost and latency,
  which C3 decided) and is reported as a finding to the founders, not tested.

## 3. Semantic Scholar's 429: what was investigated, and what is not established

Before any availability or quality figure for Semantic Scholar (S2) was read from its refusals, the cause
was investigated (2026-09-30 and 10-01). **Every figure below is one request count out of the stated total.**
Network: a mobile-carrier address in Amman (AS48832), one client, sequential requests, varied queries,
unless stated.

| Question | Test | Result |
|---|---|---|
| Is the request shape right? | Official documentation (product page, OpenAPI JSON `/graph/v1/swagger.json`, release notes, FAQ), fetched directly as text — a browser was not needed; the status page is a JavaScript shell with no readable incident data. | Key in header `x-api-key` ("case-sensitive"); the client sends exactly that, lower-case, to `/graph/v1/paper/search` with valid `fields`. "The introductory rate limit for an API key is 1 RPS on all endpoints." Unauthenticated: "1000 requests per second shared among all unauthenticated users … may also be further throttled during periods of heavy use." Release notes: "exponential backoff … required." FAQ: "429 — you're sending too many requests", and "we have hit scaling issues in the past and cannot guarantee perfect availability". |
| Is the key recognised? | A bad key; the real key; no key. | Bad key: `403 {"message":"Forbidden"}`. Real key: `200`s. So the key is accepted; the refusal is not an authentication failure. |
| Where is the 429 produced? | Headers and latency of 429s against 200s. | `x-amzn-errortype: TooManyRequestsException`, `x-cache: Error from cloudfront`, none of the `x-amzn-remapped-*` headers the application adds to a 200; 0.35–0.7 s against 0.9–1.8 s. It is the vendor's API gateway answering before the application. The body is the same text keyless callers get. |
| Is it Eulen's request rate? | Spacing of requests, keyed. | Refused: 10/20 at 1.1 s; 10/20 at 1.5 s; 6/14 at 2.5 s; 41/100 at 3 s; 2/10 at 4 s; 3/8 at 5 s; 11/40 at 8 s; 6/16 at 25 s (0.04 requests a second, 25 times under the limit). **No trend with spacing.** The pacing Eulen applies cannot be its cause. |
| Is it the endpoint? | Keyed, 3 s apart, 10 each. | Search 7/10, bulk 6/10, POST batch 7/10, paper-by-id 3/10 refused; keyless search and paper-by-id 9/10. All endpoints refuse; search more than lookup. |
| Is it the `User-Agent` / bot protection? | Four agents (httpx, browser, curl, a named one), 25 each, randomised. | 10, 8, 12, 11 of 25 refused. No effect. |
| Is it the client library? | The community `semanticscholar` 0.12.0 (retries with exponential backoff, 5–60 s, up to ten tries; no pacing), retry off, against the direct client, 4 s apart, 20 each. | 10/20 against 12/20 refused. The library sends the same request and is refused as often; its only difference is retrying. With retry on, four searches were answered after 7.2, 1.2, 1.1 and 1.5 s. It is not adopted: it would add a dependency and a second pacing model for a retry loop the rung already owns. |
| Is it the network? | Keyless, 3 s apart, from the CI runner (a datacenter address) and from the mobile address. | 36/40 refused from the runner (run 36775240000); 9/10 from the mobile address. The address does not explain it. **Keyed requests were not tried from a second network** (the credential is not provisioned off this machine); that one hypothesis is untested. |
| What would production experience? | 40 turns 8 s apart, each up to three attempts 1.05 s apart within 4 s (the plan's `attempts = 3` inside the provider's share). | 36/40 answered (90 %); 29 at the first attempt (72.5 %); 1.52 s mean when answered. |

**Conclusion, limited to what was shown.** The refusals come from the vendor's gateway, are independent of
Eulen's pacing, of the request's shape, of the client, of the endpoint and of the address (for the keyless
pool), and occur at a rate that is neither zero nor rising with load we apply — which is what the vendor
documents as load-shedding. They are therefore not evidence that Eulen is too fast, and the integration
treats them as a transient refusal: a short pacing cooldown (`rate_limit_penalty_seconds = 1.1`), up to three
attempts inside the provider's share, each re-entering the pacing gate. Whether the keyed rate is specific to
this key or this network is not established, so **S2's availability is measured, not assumed, under the
production policy (§7), and re-measurable offline if new evidence arrives.**

CORE needed no such investigation: 20 sequential and 20 parallel searches were all answered, its
`X-RateLimit-Limit` is 500 (window unstated), and its one anomaly — a `301` to the trailing-slash path — is
handled by using the documented path. CORE has no maintained client library for its current API (the only one,
`oacore/pyoacore`, was generated in 2018 for v2 and is not used). The other providers' libraries (`pyalex`,
`habanero`, `arxiv`, `biopython`) were not evaluated: they would replace code that already passes recorded and
live tests with a second implementation of the same requests, and none has a fault to cure.

## 4. Sources and arms

A *source* is a provider asked in one language. For an **Arabic** question the recorded sources are
`openalex-en, openalex-ar, doaj-en, doaj-ar, crossref-en, pubmed-en, springer-en, arxiv-en, core-en, core-ar,
semanticscholar-en, semanticscholar-ar` (12); for an **English** question the eight `-en` sources. `-en` is the
question as written (English) or the router's English terms (Arabic); `-ar` is the Arabic words. Arms:
`after` and `english` (as before), and `added-en` / `added-ar` (`tools/free_stack_v2.ADDED_ARM_POLICIES`,
frozen). CORE asks a conjunction then a disjunction over title and abstract, 20 results a search; S2 asks one
request over the leading words, 100 results, trimmed to 50 after dropping abstractless records.

## 5. The family of configurations

A configuration is a non-empty set of sources fused by reciprocal rank (K = 60, equal weights, credibility
ordering as shipped). Its page for a query is the fusion of the sources that were measured for that query; a
query with no measured source of the set takes the shared fallback `openalex-ar` (as in the C4 family), so a
configuration cannot gain or lose on the queries the router gave no English terms for except through an
`-ar` source. Arabic: all 4 095 subsets of the 12 sources. English: all 255 subsets of the 8. A4 is
`{openalex-en, crossref-en, openalex-ar}` (Arabic) and `{openalex-en, crossref-en}` (English); the C4 family
and its named configurations are unchanged and still reproduced.

## 6. Phases, data and metrics

* **Phase E — explore (the held-out set, v2).** Its results were read to choose A4, so it is an
  *exploration* set here: its scores may choose what is tested, never what ships.
* **Phase C — confirm (the sealed set, v3).** 200 questions (100 per language, ten per discipline), authored
  after v2 was read and frozen by digest (`queries-v3.freeze.json`). Only the shortlist frozen in §9 is scored
  on it for the decision.
* **Metric.** nDCG@10, fixed depth, ideal = the query's whole graded pool, grades by the committed grader;
  primary on the **reranked** page (the page a student sees — `candidate_ranking.rank` with the hosted
  reranker over the shipping shortlist), screening on the fused page. A query is scored only if every pooled
  work is graded; no imputation. Paired percentile bootstrap, 10 000 resamples, seed 20261001.
* **Pool.** For every configuration scored, the union of its fused top ten and its reranked top ten.

## 7. Operational gates (applied before any quality comparison, on all queries of v2 and v3)

| Gate | Threshold |
|---|---|
| Availability | lower 95 % Wilson bound of the rate at which a consultation is answered **within the provider's production policy** ≥ 0.90. For a provider whose plan allows one attempt this is the first-attempt rate, exactly as in C4. For one that allows `attempts` tries (Semantic Scholar: three), a consultation counts as answered if it was answered by its first `attempts` tries and within the provider's 4 000 ms share. The first-attempt rate is reported beside it. |
| Latency | p90 of the answering call ≤ 4 000 ms |
| Text | share of returned works with an abstract ≥ 300 characters; below 0.30 is *fallback-only* |
| Capacity | at 10 000 academic turns a day, the share of turns the provider's pacing row admits ≥ 0.90; otherwise *not sole-capable*; a ceiling money removes is reported with the cost of lifting it |

A provider that fails availability or latency is removed from the family before quality is compared. One that
fails only capacity or text may be used but never as the plan's only source. S2's refusals are measured on
these terms and **not excused by §3**: the investigation says why they occur, not that they do not matter.

## 8. The decision rule (Phase C, reranked page)

Write a *plan* as `J = (P, N)`: `P` a set of `-en` sources asked of **every** question, `N` a set of `-ar`
sources asked of Arabic questions only. `J` is scored on English questions as the configuration `P` and on
Arabic questions as `P ∪ N`. The shortlist (§9) is closed under this: every Arabic shortlist member
`P ∪ N` brings `P` into the English shortlist.

1. Remove sources that fail a gate (§7).
2. For each language, `M_language` is the shortlisted configuration with the highest mean reranked nDCG@10
   on v3. `J` is **non-inferior in a language** if the upper 95 % bound of the paired difference
   (`M_language` − `J`) is below **δ = 0.02**.
3. `J` is **admissible** if it is non-inferior in **both** languages. This is the guard against improving one
   language at the other's expense: a plan that is better for Arabic by a margin but more than δ worse for
   English than the English best is not admissible, and the reverse.
4. Among admissible plans choose, in order: fewest distinct providers in `P ∪ N`; then the lower p90 of the
   slowest source; then the fewer OpenAlex searches a turn (the metered cost); then the higher mean of the two
   languages' mean nDCG@10; then A4, only if everything before ties.
5. Leave-one-discipline-out cross-validation (ten folds, both languages pooled by discipline): report the
   share of folds that choose the same plan; below 70 %, choose the admissible plan with the highest fold
   agreement and report the disagreement.
6. **If no plan is admissible**, the plans that would be chosen for each language alone are reported with the
   cost of each, and **nothing is changed in production without the founders**: a per-language provider table
   is a different architecture from the language-agnostic one the principle describes.
7. A4 is replaced only if step 4 chooses something else. Keeping A4 on a tie of everything is the last
   resort in the order, not the first.

## 9. Exploration (Phase E) and the frozen shortlist

1. Score all configurations of §5 on v2's fused page, each language separately, after grading the works their
   pages newly hold. (`tools/free_stack_explore.py`; the list and the scores are committed.)
2. Per language, the **screening set** is the union of: the 12 highest by mean fused nDCG@10; for each number
   of providers 1 to 6, the best; every single source; A4 and A2; A4 plus each of `core-en`, `core-ar`,
   `semanticscholar-en`, `semanticscholar-ar`, `core-en+core-ar` and `semanticscholar-en+semanticscholar-ar`
   (English: the `-en` ones); and, closing it under §8, the `P` of every Arabic member. Capped at 40 a language
   by dropping the lowest-ranked fused members not in the last three groups.
3. The screening set is reranked on v2 (the real ranking stage and hosted reranker). The **shortlist** is the
   six highest by reranked nDCG@10 per language plus the references (A4, A2, singles of the new sources),
   closed under §8. **It is committed (`eval/launch/free-stack-v3/shortlist.json`) before any v3 list is
   scored**; nothing is added to it afterwards.

## 10. Reranker shortlist depth

The reranker sees the first `retrieval_rerank_candidates = 40` fused works. The chosen plan (and A4) are
reranked on v3 at depth 40 and depth 80. Depth 80 replaces 40 only if the lower 95 % bound of (80 − 40) is
above 0 in **both** languages and the reranker's p90 at depth 80 stays under half its 3-second timeout.

## 11. What will be reported whichever way it comes out

Per language and per discipline: the tables of §8 with intervals; the reranked and fused pages; the blind-spot
decomposition (§2) recomputed with the new sources on v2 and on v3; Arabic-text works' share and relevance rate
on the page; every provider's operational record (first-attempt and production-policy availability, latency
percentiles, calls and searches a turn, citable-text share, capacity at 1 000, 10 000 and 100 000 turns a day,
cost); the out-of-sample shortfall (how much worse the plan chosen on v2 scores on v3 than on v2); and the cost
of the campaign. A source whose lists could not be obtained for a query is a missing cell, never a zero.

## 12. Deviations

None recorded at the time of writing.
