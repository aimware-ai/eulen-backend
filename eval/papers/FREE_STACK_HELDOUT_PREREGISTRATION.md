# Free academic stack — held-out pre-registration (C4)

**Written 2026-09-30, before the held-out queries were put to any provider, router or grader.**
The queries (`eval/websearch/queries-v2.json`, 200 of them) were authored and pinned first
(`queries-v2.freeze.json`, digest below); this document was committed before the first held-out
`gate`, `router`, `discover` or `grade` invocation, and the history of the repository is the proof of
that order. Anything that differs from what is written here is recorded in §10 as a deviation, with
its date, and is never folded in silently.

It succeeds `eval/papers/FREE_STACK_PREREGISTRATION.md` (the tuning campaign's), which declared "no
held-out split" as a founder decision and every number in `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` a
tuning number. This is the confirmatory round that report said was owed.

---

## 1. What this decides, and what it cannot

Six decisions in the final report were chosen by reading results on the 100 tuning queries
(`eval/websearch/queries-v1.json`): the fusion weights and rank constant, PubMed's removal from the
English plan, the Arabic provider subset (OpenAlex + DOAJ + translated Crossref), the router-supplied
English terms, the credibility tie-break, and the hosted reranker. A number computed on the set a
decision was chosen on cannot confirm the decision. This round asks whether each still holds on
queries that took no part in choosing it.

It can **confirm**, **fail to confirm**, or **contradict** a decision. It cannot *reverse* one:
a `[DECIDED]` item reopens only by a founder's decision (§9), never by this tool's verdict.

## 2. What is frozen

| Frozen | Where | Pin |
|---|---|---|
| The held-out queries | `eval/websearch/queries-v2.json` | content digest `d282615cbbfd1a1287838a334156820ff0eff87f30295a98dd9ac8aa12a5f72f` |
| The production plan tested | `eulen/knowledge/external/plans.py` | `retrieval_code_sha256` in each run header (`tools/free_stack_provenance.RETRIEVAL_CODE`) |
| The grader prompt | `tools.paper_retrieval_comparison.GRADE_PROMPT` | digest `a279c484f2f5b973e1a4b34c37b9246423440e73a1c8b766e515e5945d706e74`, recorded in the grade run header |
| The router | `eulen/knowledge/routing.py` | instruction and escalation-clause digests in the router run header |
| The metric, the family, the tests | `tools/free_stack_report.CONFIRMATORY` | this document, §3 |
| The reranker route | `OPERATIONS.md` "The rerank stage ships hosted" | route and model in the rank run header |

The implementation was frozen before the first held-out run except where a defect was found *by*
the run in the harness itself; each is a §10 deviation. **No production behaviour is tuned on the
held-out set.** The retraction fix and the latency instrumentation that landed on this branch before
the run (`candidate_ranking.rank`, `academic.py`) are recorded in the run headers' code digest.

## 3. The confirmatory family

**Unit:** the query. **Grade:** 0–3, relevant at 2, by the production model on the production route,
blind to arm and provider, pooled per query. **Page:** the first ten distinct works.

**Primary metric: nDCG@10, `fixed_depth`** (a missing position is zero gain; the ideal is the query's
whole graded pool; exponential gain) — recall-aware, and the metric every topology decision in the
final report was read against. Precision@10 (over ten, and over the works returned) and the
self-normalised nDCG are reported beside it as secondary readings, never as the test.

Seven contrasts, each "`a` beats `b`" with `a − b` tested two-sided on the primary metric:

| Id | Language | `a` | `b` | Decision under test |
|---|---|---|---|---|
| T1 | ar | production plan | `before` (the stack as it shipped) | the query-construction, routing and fusion work |
| T2 | en | production plan | `before` | the same in English, plus no regression |
| T3 | ar | production plan | OpenAlex alone | adding DOAJ and translated Crossref |
| T4 | ar | production plan | production + PubMed + Springer + arXiv on translated terms | removing three providers from the Arabic plan |
| T5 | en | production plan | production + PubMed | removing PubMed from the English plan |
| T6 | ar | production, hosted reranker | production, no reranker | the reranker, Arabic |
| T7 | en | production, hosted reranker | production, no reranker | the reranker, English |

**Test and multiplicity.** A paired percentile bootstrap (10,000 resamples, seed 20260930) gives the
interval and a two-sided bootstrap p-value per test; the seven p-values are **Holm–Bonferroni
adjusted as one family at α = 0.05**. A test is read:

- **confirmed** — the adjusted test rejects, and the difference is in the predicted direction;
- **not confirmed** — it does not reject. The record carries the paired standard deviation and the
  **minimum detectable effect** (80 % power, α = 0.05) of that sample, so a null is read as "this
  design could not have seen an effect under *m*", never as "there is no effect";
- **contradicted** — it rejects in the opposite direction.

T2 additionally reports **non-inferiority**: the English plan is no worse than `before` if the lower
bound of its interval exceeds −0.03 nDCG@10 (a third of the smallest tuning effect).

**Sensitivity, reported beside every test and never instead of it:** the discipline-clustered
bootstrap (resample disciplines, then queries within), the same contrast restricted to queries where
every provider the plan asked answered, and the three secondary metrics.

## 4. Sample size

A query is a pair of pages, and the noise in a paired difference depends on how much the arms differ:

| Contrast kind | Tuning campaign's paired SD | 95 % half-width at n = 100 | MDE, 80 % power, n = 100 |
|---|---|---|---|
| Incremental (one provider added or removed; the reranker) | 0.11–0.14 | ±0.022–0.027 | 0.031–0.039 |
| Whole pipeline (T1, T2: before vs after) | 0.37–0.41 (nDCG), 0.30–0.33 (P@10) | ±0.07–0.08 | 0.105–0.115 |

The tuning effects these tests confirm are +0.068 (Arabic subset), +0.086 (PubMed removal) and
+0.12 to +0.19 (before vs after): each is above its contrast's MDE at n = 100 per language. The
whole-pipeline contrasts are the least powered, and they are read with their intervals. The tuning
campaign's n = 50 gave MDEs of 0.044–0.055 and 0.15–0.16; 100 per language halves them in variance.
The figures above are **expected** from the tuning set; the campaign reports the held-out sample's own
SD and MDE beside every test.

## 5. Estimation, not testing

No hypothesis is tested here, and no interval is called a confirmation.

1. **Provider marginal contribution**, per language and provider: the production page against the page
   without the provider (a planned provider), or with it (PubMed in English; PubMed, Springer and
   arXiv in Arabic), on the queries where it was measured, with n. **Springer**, **DOAJ** and
   **arXiv** are the ones the final report listed as unquantified.
2. **Coverage and outcome mix** per provider: measured, refused, timed out, failed, unavailable.
3. **Per-provider latency** — the vendor's answer time and Eulen's pacer wait, separately, with
   bootstrap intervals on the median, p90 and p99.
4. **The credibility replay**: the page under the recorded signals against the same fusion with them
   ignored, and against the best and worst order over every exact tie.
5. **The router**: language detection, term and phrase yield, fallback rate, latency and metered cost,
   through `Router.classify` inside `MeteredInference.turn`.
6. **The reranker's** call latency, outcome mix and input tokens.
7. **A tuning-set refresh** on the same corrected harness — exploratory, since those queries chose the
   decisions.

## 6. Missing providers

A provider that refuses a call is **missing for that query, not zero**. The rules, fixed here:

- A refusal is retried within bounds (`tools.free_stack_trace.DEFAULT_RETRY`): a stated `Retry-After` up
  to two minutes, else a 10 s / 30 s backoff, three tries; a longer `Retry-After` is not waited out.
  There is no proxying, no `User-Agent` variation and no request the provider's production code would
  not make.
- Three consecutive refusals open that provider's circuit for ten minutes. While it is open the
  provider's cells are recorded `unmeasured` with the reason; `--retry-unmeasured` later re-asks only
  the missing cells, and the log is append-only.
- A provider's **contribution is read as an estimate only if it was measured on at least 90 % of the
  queries it was planned for** (`MEASURED_FLOOR`). Below that the figure is printed with its n and
  marked not estimable.
- A missing planned provider contributes nothing to the production page — what production does with a
  provider that refuses — and the same test is repeated on the queries where every planned provider
  answered.
- Each run begins with a reachability gate that asks each provider one canary question with no
  retries. Its rows are kept whether or not the run proceeds.

## 7. Leakage and independence

- The 200 queries were written without querying any provider, index or grader with them. They repeat
  no tuning topic (`tools/free_stack_split.py`: by id, by text, and by normalised character-trigram
  similarity under 0.5; the closest pair scores 0.358 and shares only a "difference between" template).
- No held-out id appears in any tuning artifact (`tests/tools/test_free_stack_split.py`).
- The held-out set is **spent** for any decision later tuned on it; a further change chosen by reading
  these results needs a new set (v3).
- Grading is pooled per query and blind: the pool is the top of *every* provider subset's page plus the
  production shortlist, so no work any arm can page is ungraded, and an ungraded work on a page is an
  error, not a zero (`tools.free_stack_metrics.UngradedError`). One grader, one prompt.
- The `after` arm asks what production asks: the router's own decision, at `retrieval_candidate_limit`.
  The router is a model, so its decisions are drawn **once per query**, recorded, and reused by every
  arm; the retrieval numbers are conditional on that draw.
- The credibility replay is exact for a cold `source_records`, which is what an evaluation database is;
  a warm production store adds whatever earlier turns wrote. The replay is asserted equal to
  `candidate_ranking.rank` on Postgres (`tests/tools/test_free_stack_replay.py`) and, per query, to the
  order the rank stage recorded.

## 8. Procedure

```
uv run --env-file .env python -m tools.free_stack_split check
uv run --env-file .env python -m tools.free_stack_v2 gate     --network <label>
uv run --env-file .env python -m tools.free_stack_router      --split heldout --network <label>
uv run --env-file .env python -m tools.free_stack_v2 discover --split heldout --network <label>
uv run --env-file .env python -m tools.free_stack_v2 pool     --split heldout
uv run --env-file .env python -m tools.free_stack_v2 grade    --split heldout
uv run --env-file .env python -m tools.free_stack_rank        --split heldout --network <label>
uv run python -m tools.free_stack_report --split heldout
```

Every stage writes a `run` line to `eval/papers/free-stack-v2/runs.jsonl` first: the git commit and
dirty flag, a digest of the retrieval code, the inputs' digests, a settings snapshot with every
credential reduced to whether one is configured, the interpreter and library versions, and a network
*label* (never an address). `tools.free_stack_report` and the CI `evidence` job regenerate the
committed report from the committed evidence.

## 9. What a contradiction triggers

A `contradicted` verdict is reported to the founders with the numbers and the options — keep, revert,
re-tune on a new held-out set — and nothing in the plan, the fusion weights or the reranker
configuration changes until they decide. A `not confirmed` verdict changes nothing and says how large
an effect the design could have seen.

## 10. Deviations

*(Append-only. Each entry: the date, what differed, why, and which numbers it touches.)*

**D1 — 2026-09-30, the router pass stopped on a production defect and was resumed.** At `ho-en-033`
the router's structured call was truncated at `max_tokens` and `instructor` raised
`IncompleteOutputException`, which `StructuredOutput.parse` did not catch; it escaped `Router.classify`
and failed the turn. That is a defect in shipping code (fixed in `eulen/inference/structured.py`: the
truncation is now a `ValidationError` like any other unparseable answer, so the router's documented
fallback applies). The 32 decisions recorded before the fix stand as written; the pass was resumed
as run `d3059090bba8` from `ho-en-033` (the first 32 decisions belong to run `896b9673af5e`). After the
fix two Arabic queries (`ho-ar-052`, `ho-ar-073`) ran to the 16 000-token output ceiling on both the
first call and its retry and are recorded with `degraded: true` — the router's documented fallback,
counted in the report's router section, not dropped. Touches: `router-heldout.jsonl` only (decisions
are independent per query).

**D2 — 2026-09-30, the first held-out discovery sweep was aborted after 11 queries and restarted.**
Springer's open-access API answers a query with no hits by `404 "No data was found for the given
query"`; `SpringerProvider` treated it as a failed request, so the sweep recorded legitimate empty
answers as failures and counted them towards the provider's failure threshold. The partial file is
preserved unedited as `eval/papers/free-stack-v2/aborted/calls-heldout.attempt-1.jsonl` and is read
by no report. The provider was fixed (`providers.get_json(empty_when=...)`) and the sweep restarted
from the first query. Touches: nothing in the reports; the aborted attempt is evidence of the defect.

**D3 — 2026-09-30, Springer no-match `404`s in the `before` arm are read as empty answers.** The
`before` arm reproduces the tuning campaign's legacy Springer path, which returns an empty list for
any non-200, so its calls were recorded `failed` with status `404`. `tools.free_stack_data.interpreted`
reads an event as `empty` only when the provider is Springer and *every* attempt ended in `404`; the
log is not edited, the cell carries `reinterpreted`, and the report's coverage section counts the
cells read this way (`cells_read_as_an_answer`). Touches: Springer's `before`-arm coverage only.

**D4 — 2026-09-30, arXiv was completed by five `--retry-unmeasured` passes.** The first held-out
sweep measured arXiv on 159 of its 386 asked cells before the provider's circuit opened (429 without a
`Retry-After`, some calls taking 15–29 s). Five further passes separated by at least 25 minutes
(§6's rule) re-asked only the missing cells. arXiv ended **measured on every cell it was asked**
(`after` 186 of 186, `before` 200 of 200). The unmeasured lines from the earlier passes remain in
`calls-heldout.jsonl`; the latest line for a cell is the one the report reads. Touches: arXiv's
coverage and its contribution estimates.

**D5 — 2026-09-30, grading stopped on an exhausted inference balance; the founders directed the
analysis to proceed on the pairs graded.** The grading pass wrote 7 826 grades and then every call
was refused with `HTTP 402 "You need positive balance to do inference"`; a regrade at lower
concurrency was refused the same way and was stopped. **6 351 of the 14 177 pooled pairs are
ungraded** (`grade: -1`, kept in `grades-heldout.jsonl`). The founders directed that no grading be
performed or retried and that the analysis be recalibrated around the pairs available. Consequences,
all mechanical:

- *The rule.* A query is scored only if every work pooled for it has a grade (`Grades.incomplete`).
  An ungraded pair is never scored as irrelevant, and no grade is imputed. The rule reads the grades
  file alone, so what is left out is decided by the order grading ran in — ascending query id within
  a language — and not by how any arm performed.
- *What remains.* Arabic: 96 of 100 queries (the four left out each have one ungraded pair from an
  earlier call that returned no grade for it); all ten disciplines are present. English: **21 of
  100** — `ho-en-001` to `ho-en-022` except `ho-en-019` — covering three disciplines
  (`engineering_cs` 9, `medicine_health` 10, `natural_sciences` 2). English contrasts (T2, T5, T7)
  therefore describe those three disciplines, not the English set; their minimum detectable effects
  are in the report beside each interval, and **no English result is to be read as confirming or
  refuting a decision for English generally**.
- *What is unchanged.* The seven contrasts, the metric, the Holm family (all seven are testable), α,
  the bootstrap and the decision rule are as registered in §3–§5. The sample sizes in §4 were the
  design's; the sizes actually analysed are the report's `analysis_set` and each test's `n`.
- *What does not depend on grades* — provider coverage, latency, the router, the credibility signals'
  recording — is reported on every query the sweep asked.

**D6 — 2026-09-30, the tuning-split refresh was not run as a graded evaluation.** It needs grading
of a second pool, which D5 rules out. What was run on the tuning split is the router (100 decisions
inside `MeteredInference.Turn`), which is what the ad hoc term comparison needs; `tuning.json`
reports that and nothing else, and says so in its `_what`. The tuning campaign's own committed
figures are untouched.

**D7 — 2026-09-30, the rank stage was restricted to fully graded queries, and refused reranker calls
were re-asked.** A ranking exists to be scored, so `rank` skips a query with an ungraded pair
(117 queries ranked). The first pass logged 12 consecutive `degraded:error` calls (`ho-en-013` to
`ho-ar-003`, 12:24:32–12:24:57 UTC, about 0.25 s each) between calls that were reordered normally;
the telemetry does not record the status, but a direct request to the same route minutes earlier had
answered `402 "You need positive balance"`, so the account's balance was the likely cause and the
window was transient. `rank --resume` asked those twelve again (12:30 UTC) and all were reordered;
the refused lines stay in `ranked-heldout.jsonl` and the report reads the latest. A degraded
call is treated as missing (`was_reranked`), never as "the reranker changed nothing".

**D8 — 2026-09-30, four report additions were made after the held-out results were first read.**
`analysis_set` (D5), the `was_reranked` gate (D7), the T2 non-inferiority reading's
`interval_half_width` / `could_be_established`, and `production_as_recorded` — each contrast that
uses the `production` arm repeated with the page the shipping ranking stage recorded instead of the
offline replay, added because the replay and the recorded page differ by one work on 11 of the 96
Arabic queries. None changes a decision rule, a contrast or an adjusted p-value; each is a
transparency or sensitivity reading printed beside the registered one.

**D9 — 2026-10-17, the fusion rule stopped counting one provider's own repeats twice, and the
round's records were re-derived.** `fusion.fuse` scored every row a provider returned, so a work
one provider returned twice scored `1/(60+0) + 1/(60+1)` while every work below it was ranked one
place lower than its own list placed it. The sum exists to read agreement between independent
systems; a system repeating itself is not agreement, so a provider's distinct works now score once
each, at the position of the first copy, and every copy's text and signals are still merged. Measured
over the round's recorded lists: the fused order at the reranker's depth (40) changes on 2 of 200
questions (both English), A0's page — the shipped plan — changes on none, and across every recorded
configuration 302 of 14 739 ranked triples hand the reranker a different candidate list. Touches,
all mechanical: the pool was re-derived under the rule (the union gains `(ho-ar-082,
doi:10.1111/jcc4.12030)` and loses `(ho-ar-082, doi:10.1787/9789264174559-en)`, the rest is the
staged partition), the five pairs the changed pools newly require were graded — five calls across
two runs, recorded in `runs.jsonl` at `real_cost_usd` 0.00002496 and 0.00011004 — and the five
derived records were regenerated. The analysis set is unchanged at **100 of 100** Arabic questions,
all five confirmatory verdicts remain `confirmed`, and `heldout.json`'s means move by at most 0.005.

**The reranked pages are left as recorded, deliberately and for a measured reason.** The hosted
`Qwen/Qwen3-Reranker-0.6B` route does not reproduce its own orders: of the triples the campaign
ranked twice with identical recorded inputs — sources, candidate count and shortlist all equal —
**67 of 220 differ** (12 of 12 in `ranked-heldout.jsonl`, 55 of 208 in `ranked-lattice-heldout.jsonl`),
and six fresh control re-runs of triples this change cannot touch differed from their recorded order
in six of six cases with identical candidate sets. Re-ranking the 302 triples would therefore replace
the round's measurement with a different draw, not reconcile it, so the primary (reranked) figure
stays the round's own and only the fused/screening side is re-derived.

**This entry is the round's formal recognition of that non-reproducibility, not a workaround for
it.** §3–§5 register a *recorded* page per query and one measurement per pair; no decision rule asks
the reranker to be asked again, and L11 already records the same property for A0's page, which cannot
be re-run at all. What the evidence therefore claims — and all it claims — is that each recorded page
is the dated measurement the round took, auditable against the candidate list that produced it. It
does not claim, and must never be read as claiming, that a later run would reproduce it.

## 11. Limitations declared now

1. **The queries are authored, not sampled** from traffic (there is none). External validity is bounded;
   internal validity is not, because every arm and provider receives the identical set.
2. **One grader, one model.** The Arabic grader's validation (0.85 agreement on 40 pairs) is inherited
   from the tuning campaign and not repeated.
3. **One network at a time.** A provider's behaviour depends on where it is asked from; each run names
   its network label, and a provider measured from one label is not thereby measured from another.
4. **First messages only.** The router is measured on a thread's first turn with region A; a follow-up's
   terms depend on what it refers back to, which is a different set of questions.
5. **Vendor drift.** Providers change; the record is a dated measurement (`started_at` on every call).

## 12. Evidence

| File | Holds |
|---|---|
| `eval/websearch/queries-v2.json`, `queries-v2.freeze.json` | the held-out set and its pin |
| `eval/papers/free-stack-v2/runs.jsonl` | one header per stage invocation |
| `eval/papers/free-stack-v2/gates.jsonl` | every reachability gate |
| `eval/papers/free-stack-v2/router-<split>.jsonl` | the router's decision, cost and latency per query |
| `eval/papers/free-stack-v2/calls-<split>.jsonl` | every provider call: outcome, timing, HTTP, works with signals |
| `eval/papers/free-stack-v2/works-<split>.jsonl.gz` | the graded pool's texts |
| `eval/papers/free-stack-v2/grades-<split>.jsonl` | every grade |
| `eval/papers/free-stack-v2/ranked-<split>.jsonl` | the rank stage's orders and the reranker's telemetry |
| `eval/launch/free-stack-v2/<split>.json` | the report |
| `eval/papers/free-stack-v2/MANIFEST.json` | the fingerprint of each file above |
