# Free academic stack — pre-registration: before/after retrieval quality

**Written 2026-09-19, before any graded score existed.** The implementation was frozen at the
commit this file is part of; `tools/free_stack_retrieval.py` and the provider adapters were not
edited after the measurement began except where a defect was found *by* the measurement, and
every such edit is recorded in §7 as a deviation rather than folded in silently.

---

## 1. What this measures, and why it is comparable to 0.071

`eval/launch/exa_vs_firecrawl.json` reports the free academic stack's precision@10 as **0.158
English and 0.071 Arabic** on `eval/websearch/queries-v1.json` — 50 Arabic and 50 English
student questions, ten disciplines, five per discipline per language.

This measurement re-takes that same quantity, on that same query set, at the same depth, with
the same identity rule and the same grader, so the two readings are the same question asked
twice rather than two different questions that happen to share a name.

**Fixed:** the query set (all 100); `LIMIT = 10`; the provider set (the same six vendors); the
credentials; the canonical identity rule (DOI → PMID → PMCID → arXiv → normalised URL,
`tools.paper_retrieval_comparison.key_from_url`, imported rather than reimplemented); the grader
and its prompt; `RELEVANT_AT = 2`; blind pooled grading.

**The one variable:** how each provider is asked, and how the answers are ordered.

| Arm | What it does |
|---|---|
| `before` | The **shipping** request shapes: the student's sentence into whatever parameter each provider's module used, keyed where this deployment now holds a key, one call per provider, results concatenated in provider order and cut at 10. This is the stack as it was, with the credentials the defect work supplied. |
| `after` | The same six providers through `query.build` → `plans.select` → each provider's own renderer → `fusion.fuse`. |

**The `before` shapes are re-implemented in the harness, not imported.** The providers no longer
contain them, and a measurement that imported the fix it is testing would report on a system
nobody shipped. This is item 6's own precedent: its `OA` arm kept OpenAlex's legacy shape in the
harness beside the production class.

## 2. What is deliberately *not* in the `after` arm

No cross-encoder and no database. Item 6's precision@10 measured **what the providers return and
how the rung orders it**, and the rerank stage is a third variable that would confound a
before/after of retrieval. Fusion supplies the ordering signal in this measurement; the reranker
is measured separately or not at all.

No translation. `RoutingDecision.retrieval_terms` is empty, so `plans.ARABIC` consults only the
two Arabic-capable surfaces — OpenAlex and DOAJ. **That is a deliberate understatement of the
`after` arm**, not a limitation of the implementation: the English-only providers are reachable
for an Arabic question through the router's terms, and this run does not supply them. A gain
measured with the Arabic surfaces alone is a floor.

## 3. Relevance grading

Unchanged from item 6: each unique `(query, work)` pair is graded **0–3** against the question on
the work's own title and abstract, by the production model on the production route, in a pool
that is shuffled with a fixed seed and says nothing about which arm returned what.
**`relevant = grade >= 2`.**

**The Arabic grader's validation carries over rather than being re-run.** Item 6 validated this
exact grader and prompt against an independent rater on 40 Arabic pairs at 0.85 binary agreement
against a 0.70 floor (`eval/papers/rater-v1.json`). This run changes neither the grader, the
prompt, the model, nor the evidence it is shown, so re-validating would be re-measuring a
constant. The limitation is recorded in §6.

## 4. Metrics and the decision rule

**Primary: precision@10, per language.** Per query, `|top-10 ∩ relevant| / 10`, averaged over the
queries of that language. Reported for both arms.

**Paired**, because both arms answer the identical queries: mean paired difference with a
percentile bootstrap, 10,000 resamples, seed `20260919`, using item 6's own `paired`.

**"Improved" means the paired 95 % interval for `after − before` excludes zero, in Arabic.**
Arabic is the language the task is about and the language the defect was found in, so it is the
one the claim is staked on. English is reported beside it as a **no-regression** obligation, not
as a target: the change adds structure to queries that worked, so the risk there is a loss, and
the rule is that a materially negative English interval is a failure whatever Arabic does.

## 5. Power, stated before the numbers

n = 50 per language, two arms, paired. The unpaired 95 % half-width for a proportion near 0.5 is
`1.96·sqrt(0.25/50) ≈ ±0.14`; the paired interval is tighter by however much the arms covary,
which is why the paired one is reported. **A difference smaller than its interval is reported as
"not separated at this sample size", never as an improvement.**

## 6. Limitations, declared now

1. **No held-out split** — a founder decision, recorded. Every number here is a tuning number.
   The compensation is that every production change is justified by vendor documentation or by a
   measured mechanism (`eval/papers/free-stack-probes.json`) rather than by a score, and that the
   implementation was frozen before the run.
2. **The Arabic grader is inherited as validated, not re-validated here.**
3. **The `after` arm is understated**: no translation, so four of six providers are not consulted
   on Arabic.
4. **DOAJ was serving a `403`** throughout most of this work — provoked by an unpaced probe that
   exceeded its documented two requests per second, and outlasting a plausible per-turn cooldown.
   Both arms lose it equally, so the comparison is fair; the `after` arm's reach is understated
   by whatever DOAJ would have contributed.
5. **Queries are authored, not sampled from traffic.** They bound external validity, not internal:
   every arm receives the identical set.
6. **One arm is one provider set, not one architecture.** The `before` arm is the stack with the
   supplied keys, which is not identical to the 2026-09-18 baseline (that machine had no
   OpenAlex or Springer key, and its Arabic figures had no OpenAlex-inclusive baseline at all).

## 7. Deviations recorded during the run

- **`plans` rungs were corrected after the first smoke test.** `openalex` was named with three
  rungs and budgeted two calls, so the ladder truncated at `strict` + `relaxed` and never reached
  the disjunction that answers an Arabic question — the harness's first four queries returned
  zero Arabic works. Corrected to `("strict", "broad")` before the measurement run started. This
  is a defect the measurement found in the change itself, and it is recorded rather than hidden
  because the alternative is a report on a build that never existed.
- **The harness's `before` arm paced every provider with one limiter.** A single `Limiter` was
  awaited by all six calls, so CrossRef, PubMed, arXiv and Springer were paced at OpenAlex's five
  requests a second; arXiv — documented at one request per three seconds — answered `429`, and
  those `429`s were visible in the `after` arm's error count as well. Corrected so each provider
  holds its own documented rate, and the first discovery pass is discarded. A `before` arm that
  trips a vendor's limiter is not the stack as it shipped.
- **Both passes ran with DOAJ serving `403`.** Provoked by an unpaced probe earlier in this work
  that exceeded DOAJ's documented two requests per second, and still being served roughly an hour
  later. Both arms lose DOAJ equally, so the comparison stays fair, but the `after` arm is
  reduced in Arabic to a single provider (OpenAlex). This is stated rather than worked around:
  a measurement that quietly waited for a vendor to forgive it would not be reproducible.
- **The second round changed the implementation, so it is a new measurement.** Three defects were
  found and fixed after the first round: the RRF weights sat below fusion's own rank decay and
  eliminated four of six providers, Springer's abstract arrives as an object and was being fed to
  a function that accepts only text (discarding every record it ever returned), and the harness's
  `before` arm paced every provider with one limiter. The second round's `after` numbers therefore
  *replace* the first round's rather than reproduce them, and `L3` no longer reconstructs the
  first round's recorded arm (56/100 where it was 100/100). Reported as a replacement, not as a
  confirmation of the first round.
- **The weight equalisation was argued before it was measured.** The justification is algebraic —
  a weight-`w` provider's rank-1 work scores `w/61` and cannot reach the page below `w ≈ 0.87`
  while a weight-`1.0` provider fills ten positions — and it was written down before the effect was
  computed. The effect was then reported at +0.020 with an interval that includes zero rather than
  as a gain.
- **Three arms of the ablation are derived, not re-run.** `L1` and `L2` are reconstructed offline
  from recorded per-provider lists. `L0` reproduces the recorded `before` arm on 100/100 queries,
  which is what licenses the derivation. That is a weaker warrant than an independent run and it is
  the reason the reconstruction check is reported at all.
- **Two investigations were delegated and not completed.** The translation path and the reranker
  were assigned to a sub-agent that exhausted its turn budget and produced no evidence artifacts.
  No numbers for either appear in this set, and the final report records them as unperformed rather
  than estimated. arXiv's contribution is likewise unmeasured: it answers `429` to every request
  from this network, which is an external blocker and not a result.
- **Those two were then completed by the lead agent, and the delegation is not cited as evidence.**
  The translation path and the reranker were measured directly, and both changed a production
  decision. Nothing from the abandoned delegation is used: its rerank grading file used a **second
  grader** (`free_stack_rerank`), and grades from two graders are two scales, so it was discarded
  rather than pooled.
- **The translated arm was first reported wrong, by 0.100.** Its first report showed Arabic precision
  falling 0.289 → 0.114 on the strength of an arm whose works were 66 % ungraded, and an ungraded
  pair counts as irrelevant — the arm was being scored on results nobody had read. Grading them moved
  it to 0.213. The tool now has a `grade` step, and the correction is recorded because the wrong
  number was briefly written down.
- **The Arabic provider subset was chosen on the tuning set.** The subset ablation compares four
  provider sets against each other on the same 50 questions, and the winning set is therefore chosen
  on the evidence it is reported against. The *direction* was argued from per-provider relevance
  rates — Crossref 55 %, OpenAlex 21 %, PubMed 3.4 %, Springer 3.0 % — before the subset ablation was
  run, and the negative subsets are reported alongside. The *magnitude* (+0.068 [+0.030, +0.108]
  against the current route; +0.189 [+0.101, +0.283] against item 6's baseline) is a tuning estimate
  with no held-out confirmation.
- **The reranker's quality sample is twelve queries per language**, not fifty. Two full sweeps were
  killed after about an hour each, which is the measured 2.3–2.5 s per candidate working against it
  rather than a harness failure. The latency result holds across candidate counts; the Arabic nDCG
  interval does not resolve at n = 12 and is reported as unresolved.
- **Two nDCG normalisations appear and are not comparable.** The full-graded-pool ideal (used for the
  campaign headline) and the arm's-own-page ideal (used for the reranker, because a reorder-only
  stage cannot be judged against material it was never given) produce different baselines for the
  same arm — 0.367 against 0.550 for Arabic `before`. Every figure in the final report states which
  one it is.

## 8. Evidence

| File | What it is | Committed |
|---|---|---|
| `FREE_STACK_PREREGISTRATION.md` | This document | yes |
| `eval/papers/free-stack-probes.json` | Per-provider mechanism evidence, every claim labelled | yes |
| `eval/papers/free-stack-raw-v1.jsonl` | Both arms' discoveries, per query | see note |
| `eval/papers/free-stack-grades-v1.jsonl` | Every `(query, work)` grade | yes |
| `eval/launch/free_stack_retrieval.json` | The report: per-language precision@10 before and after, the paired intervals, and per-query detail | yes |

The raw discovery file holds abstracts returned by six open-licence providers and is withheld
only if it exceeds the repository's practical size; `discover` rebuilds it, and the grades and
the report are what a reader needs to check the arithmetic.
