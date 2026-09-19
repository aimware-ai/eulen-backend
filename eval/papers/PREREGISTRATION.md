# §33.1 item 6 — pre-registration: Exa and Firecrawl against Eulen's free academic stack

**Written 2026-09-18, before any score existed.** Everything below — arms, identity rule,
grader, metrics, decision rule, power, and what counts as "material" — is fixed here so that
a statistic chosen after seeing the numbers cannot be presented as one chosen before.

---

## 0. What changed, and why this item was re-scoped

`EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 6 previously read *"Firecrawl `read_paper` /
`search_papers` recall vs. Elicit, bilingually"*. **Elicit is removed as a dependency and as
a candidate by founder decision, 2026-09-18**: Elicit did not answer the Enterprise-plan
enquiry, its remaining commercial plans do not meet Eulen's production requirements, and
there is no usable free plan. Item 6 is therefore **not** held for Elicit, and Elicit is not
a blocker here or anywhere downstream of here.

The intent of item 6 survives the removal unchanged, because the intent was never *"is
Firecrawl as good as Elicit"*. §33.1's own "What it decides" column says: **whether the
paper rung is a complement, a fallback, or unused (§10.9)**. That question is answered
against **what Eulen actually has for free today**, which is the right baseline whether or
not a paid vendor sits beside it. Elicit was only ever one of the systems in the pool.

**Exa (exa.ai) replaces Elicit as the candidate under investigation**, per founder
direction, and is evaluated alongside Firecrawl.

## 1. Systems under test

| Arm | What it is | Exact call |
|---|---|---|
| `B` | **The baseline: Eulen's keyless academic stack**, exactly as `AcademicSource` fans out today without keys | `DoajProvider`, `CrossrefProvider`, `PubMedProvider`, `ArxivProvider`, each `limit=10`, through the production provider classes |
| `B_oa` | `B` **plus OpenAlex on the keyless polite pool** | The same `filter`/`search` the production `OpenAlexProvider` builds, `mailto` only, no `api_key` |
| `E` | **Exa research/publication discovery** | `POST /search` `{category:"publication", numResults:10, type:"auto", contents:{highlights:{query}}}` |
| `F` | **Firecrawl research index**, as §10.9 describes it | `GET /v2/search/research/papers?query&k=10`, then `read_paper(paperId, question, k=4)` on the top 4 — the production `MAX_PAPERS_READ` |

**Why `B_oa` is reported separately rather than folded into `B`.** OpenAlex is `[DECIDED]`
in MVP (§10.7) and is the broadest Arabic surface Eulen has (§10.7.1), but it is **metered
and key-mandatory for production** (§10.7.2) and no key is configured on this machine. The
keyless polite-pool route is *not* the supported production route — `OpenAlexProvider.available()`
deliberately returns `False` without a key for exactly that reason. Running it anyway and
labelling it is the only honest way to stop `unique beyond B` from overstating what a paid
vendor adds relative to the stack Eulen has already decided to ship. **`B_oa` is the
baseline the decision is read against; `B` is reported beside it to show the size of the
OpenAlex contribution.**

**Elicit is not an arm.** Removed by founder decision (§0 above).

## 2. Identity — what counts as "the same work"

One canonical key per returned work, first match wins:

```
doi:<normalised>  →  pmid:<n>  →  pmcid:<PMCn>  →  arxiv:<id>  →  url:<normalise_url(...)>
```

`normalise_doi` (`eulen/knowledge/external/credibility.py`) and `normalise_url`
(`eulen/knowledge/external/guard.py`) are the production functions, used unchanged. A work
with no identifier at all and no URL is dropped and counted as dropped.

**Pooled relative recall is a biased measure and the bias is declared here, not discovered
later.** The pool is `B_oa ∪ E ∪ F`, so every system's *absolute* recall is overstated, and
the measure favours a system that returns many distinct works. It is used because no
exhaustive relevance judgment over the literature exists for 100 student questions, and it
is the only form of recall that is measurable at all here. Precision@10 is reported beside
it precisely because it moves the opposite way under that bias.

## 3. Relevance grading

Each **unique (query, work)** pair is graded **0–3** against the query on the work's title
plus its abstract — or, where no abstract is available, the retrieved passage or highlight
text, with which of the two was used recorded per pair.

- **Relevant = grade ≥ 2.** Fixed here.
- The grader is **the production model on the production inference route**
  (`INFERENCE_MODEL` through `InferenceClient`), so the number describes this deployment.
- **The grader is blind to provenance.** Works are pooled per query, shuffled with a fixed
  seed, and presented as one list; nothing in the prompt says which system returned what,
  and a work returned by three systems is graded once.
- Grading spend is recorded to §18.9 Group D under `Activity.PAPER_RETRIEVAL_COMPARISON`.

### 3.1 The Arabic grader is validated before any Arabic number is treated as evidence

§32.45's standing obligation — *"judging Arabic answers with an English-tuned judge model is
not obviously sound"* — is about Tier-2 numbers, and a graded-relevance judge is a new
construct that has never been validated. It is therefore validated the way
`tools/judge_validation.py` validates the existing one:

- **Sample:** 40 Arabic (query, work) pairs, drawn **deterministically by even spacing over
  the sorted pair ids**, so the sample is reproducible and does not favour whichever
  disciplines sort first.
- **Second rater:** an independent rater scores the same 40 pairs from the same evidence
  **without seeing the grader's scores**, and its scores are written before the two are
  compared.
- **Statistic:** agreement on the **binary relevant/not-relevant decision the metrics
  actually use** (the thing at risk), reported beside exact-band agreement on the 0–3 scale
  and the direction of the disagreements.
- **Floor: 0.70**, matching `tier2.MINIMUM_AGREEMENT`. **Below it the Arabic relevance
  numbers are reported as uncalibrated and are not evidence** — a finding, not a score.

## 4. Metrics

**Primary.** `pooled_relative_recall_at_10[S, lang]` = per query, `|relevant works S returned|
/ |relevant works in the pool|`, averaged over the queries of that language. Undefined when
the pool holds no relevant work for that query; those queries are excluded and counted.

**Decision metrics.**

| Metric | What it decides |
|---|---|
| `unique_relevant_beyond_B_oa[S]` | Relevant works only `S` found. **This decides "complement".** |
| `unique_relevant_beyond_B` | The same against the unkeyed stack — the value of `S` while OpenAlex is unfunded |
| `unique_relevant_beyond_other_and_B_oa` | Whether `E` and `F` are substitutes for each other |
| `precision_at_10[S, lang]` | Whether recall was bought with noise |
| `oa_eligible_share` | Whether the unique works are ones Eulen may actually use (§10.7's OA-only stack) |

**Secondary, all declared now.**

- **S1 passage usefulness** — for `F`: share of searched papers for which `read_paper`
  returns at least one passage, and the grade of the best passage. For `E`: the same over
  `contents.highlights`. Compared only where both produce passage-shaped text.
- **S2 metadata completeness** — per returned work, presence of DOI, any canonical id,
  authors, year, venue, abstract. §10.7's credibility re-ranking and §10.12's citation
  enforcement both consume these, so an absent field is a real integration cost.
- **S3 accessibility** — HTTP reachability and open-access eligibility of the returned
  locator, sampled.
- **S4 latency and reliability** — p50/p95 of the discovery call alone, per system per
  language, plus error counts and observed rate-limit behaviour.
- **S5 cost** — **measured, not estimated**: Exa's own `costDollars` per response, and the
  Firecrawl credit-balance delta across the run.
- **S6 Exa as a general web-search provider** — Exa `/search` without a category, against
  Brave, on **item 7's own three Tier-1 metrics** (`rung_yield`, `reachable_at_3`,
  `language_match_at_3`) and the same fetch pipeline, so the numbers are comparable to the
  run that closed item 7. Reported as its own question: whether Exa could replace a
  *different* retrieval component.

## 5. Statistics

- **Paired**, because every arm answers the identical queries. Mean paired difference with a
  **percentile bootstrap, 10,000 resamples, seed 20260918**, recorded in the report so the
  interval is reproducible from the raw evidence alone.
- **Exact McNemar** on the discordant pairs for binary outcomes, beside the interval.
- **"Material" means the 95% paired interval excludes zero.** Fixed here.
- **Power.** n = 50 per language. The unpaired 95% half-width for a proportion near 0.5 is
  `1.96·sqrt(0.25/50) ≈ ±0.14`; the paired interval is tighter by however much the arms
  covary, which is why the paired one is the reported one. **A difference smaller than the
  interval is reported as "not separated at this sample size", never as a winner.**

## 6. Decision rule, mapped to §10.9

Read **per language, and Arabic is a veto rather than a term in an average** (§22.1 clause
2, and the precedent item 7 set): a system that wins English and materially loses Arabic has
not won.

| Outcome | Condition |
|---|---|
| **Complement** | `unique_relevant_beyond_B_oa` is materially above zero in OA-eligible works in at least one language, **or** passage grade materially beats the abstract grade of the same works |
| **Fallback** | Adds materially beyond `B`/`B_oa` but not beyond the other candidate plus baseline |
| **Replacement** | Recall is at least the baseline's *and* it adds uniquely, at acceptable cost, latency, licensing and privacy |
| **Not adopted** | None of the above holds |

**Different roles is an admissible — and pre-declared — outcome.** If the evidence shows `E`
and `F` occupy different rungs rather than competing, that is stated as the finding and each
role is evaluated on its own terms, rather than being forced into one ranking.

**Authority.** §33.1's standing selection rule applies (founder, 2026-08-21): adopt whatever
delivers the highest efficiency, confidence and accuracy on the stated measure, without
further approval. None of the four outcomes changes a user-visible entitlement or price. The
one bound that could bite is legal: an outcome requiring terms Eulen cannot accept returns
as a commercial question rather than being adopted.

## 7. Query set

`eval/websearch/queries-v1.json` — 50 Arabic + 50 English, ten disciplines, five per
discipline per language, authored 2026-09-17 for item 7.

**Reused deliberately, and the reuse is a declared limitation.** Item 6's own plan
(`eval/launch/firecrawl_vs_elicit.json`, `measure.query_set`) asked for exactly this
artefact — *"50 Arabic + 50 English realistic Jordanian-curriculum questions, phrased the way
a student types them rather than as paper titles, stratified across disciplines"* — and
recorded that it did not exist. It now does. Two consequences travel with it:

1. These are **study questions, not literature-search queries**. A student asking for an
   explanation of photosynthesis wants an explanation, and the academic rung is one of five
   §10.1.1 may descend to. That bounds external validity: it measures the academic rung on
   the traffic Eulen expects, not on the traffic a systematic-review tool expects.
2. The queries were **authored rather than sampled from logs**, because there is no
   production traffic. It cannot bias the *comparison* — every arm receives the identical
   set — but it bounds external validity, not internal validity.

---

## 8. The evidence files, and which one is not committed

| File | What it is | Committed? |
|---|---|---|
| `PREREGISTRATION.md` | This document — methodology, fixed before any score existed | **Yes** |
| `exa-probes.json` | Phase 1: what Exa is, established by interactive navigation and direct API calls, with every entry labelled verified / documented / inferred / unsupported-marketing | **Yes** |
| `rater-v1.json` | The 40 Arabic pairs and the independent rater's 0–3 scores, written **before** the grader ran | **Yes** |
| `grades-v1.jsonl` | Every (query, work) grade, the field it was graded on, and its length | **Yes** |
| `accessibility-v1.json` | `S3`'s open-access sample, per arm | **Yes** |
| `websearch-raw-v1.jsonl` | `S6`'s discoveries, URLs hashed | **Yes** |
| `raw-v1.jsonl` | Every arm's full discovery response, including returned abstracts and page text | **No — gitignored** |

**Why the raw discovery file is not committed, stated here rather than only in `.gitignore`.**
It holds Exa's and Firecrawl's returned content verbatim, and Exa's Terms of Service 4.2(a)
bar reproducing or distributing information obtained through the Services outside narrow
exceptions. A permanently version-controlled copy is exactly what that clause reaches. It is
the same judgment `eval/websearch/raw-v1.jsonl` already makes about Brave's Search Results by
hashing every URL — applied to a body of text rather than to a list of addresses. It is also
13 MB.

**Nothing about the audit trail depends on it.** `discover` rebuilds it; `grade` and `report`
resume against whatever it rebuilds; and `read_raw` re-derives every URL-shaped canonical key
on each read, so a rebuilt file produces the same identities and therefore the same numbers.
The grades, the rater's scores and the report are what a reader needs to check the
arithmetic, and all three are committed.
