# Language-agnostic retrieval and provider selection — pre-registration (C4 close-out)

Written **2026-09-30, before any grade exists for a page this document defines and before any score is
computed for one**. It extends `FREE_STACK_HELDOUT_PREREGISTRATION.md` (the design, metrics, bootstrap,
missing-provider rules and deviations log of the held-out round, all of which still hold) and does not
replace it. Anything that differs from what is written here is recorded in §12 as a deviation, with the
date and the numbers it touches.

## 1. The principle, and what it changes about the question

**The student's language must not constrain the retrieval language or the source language.** The academic
stack is English-native. An Arabic question is understood in Arabic, retrieved for in the best English
representation the router can derive, answered from the strongest papers wherever they are written, and
*answered* in the student's language. Language mirroring belongs to the answer.

**No provider is sacred.** Provider selection is evidence-driven and production-driven: a provider that is
inferior, unreliable, redundant, slow, concurrency-limited, error-prone or otherwise harmful is dropped, and
if one provider alone is the best production choice, one provider alone ships.

The held-out round's Arabic result (T1, T3 contradicted) measured a plan that embodies the opposite
assumption, under a language check that removed the English works that plan's translated providers
returned (`eulen/knowledge/external/language.py`, docstring). So the question this document pre-registers
is not "does the Arabic plan hold up" but:

> **What is the smallest retrieval configuration that is best in production — the same for every question
> language — and what happens to the Arabic-native surfaces?**

## 2. What has and has not been seen

*Seen before this document* (and therefore not claimed as independent evidence for anything below): the
held-out round's reports — T1–T7, every provider's leave-one-out under the pre-C4 language check, coverage,
latency, the credibility replay and the reranker result — and, for the gate-off lattice, **coverage counts
only** (how many of a page's works already carry a grade). No relevance score of any gate-off page, of any
English-representation page for OpenAlex or DOAJ, or of any configuration below has been computed, because
the grades that would allow it do not exist. The 96 fully graded Arabic queries' gate-on pages are the
*seen* baseline (A0); everything else is confirmatory on data whose relevant outcome has not been read.

*Why the family is fixed here and not searched for after the fact:* the principle above is a design
argument, not a finding, and the configurations are its direct consequences.

## 3. Data

| Set | Queries | Used for |
|---|---|---|
| Arabic held-out questions (`ho-ar-*`) | 100 discovered; 96 fully graded today, the other four after grading | **Primary.** Paired contrasts, selection, cross-validation. |
| English held-out questions (`ho-en-*`) | 100 discovered; 21 fully graded today | Secondary; guards the decision for English students. Completed only under §8. |
| v1 tuning set, Arabic (`ar-*`), retained v1 grades (1 352 Arabic pairs) | 50 | **Replication (R1)** of the OpenAlex English-versus-Arabic contrast on independent data, complete-case, descriptive. Terms there came from the ad hoc prompt, not the shipping router; it is not used in any decision rule. |

Grader, prompt (digest `a279c484f2f5b973e1a4b34c37b9246423440e73a1c8b766e515e5945d706e74`), scale and
metric are those of the held-out round; a grade attaches to that prompt. Nothing already graded is regraded.

## 4. Sources and configurations

**Sources** are `(provider, query language)` pairs, each one a recorded list per query:

`openalex-ar`, `doaj-ar` (asked in Arabic; the Arabic-native surfaces) · `openalex-en`, `doaj-en` (asked in
the router's English representation — **new sweep**) · `crossref-en`, `pubmed-en`, `springer-en`,
`arxiv-en` (recorded). For an English question the six `-en` sources are the six providers asked as written.
The English representation is `phrases` then `terms` from the router's decision, as `chat/turn.py` hands
retrieval; a question with none has no `-en` list, and falls back (below). Fusion is reciprocal-rank with
equal weights and `K = 60`, unchanged; ordering by credibility signals as shipped unless §7 D5 removes it.

A **configuration** is a *primary* set of `-en` sources and a *fallback* set, and its page for one query is
the fusion of the primary sources that were measured for it, or of the fallback where none was (no English
representation exists). Every configuration in a family shares one fallback so that queries without an
English representation cannot separate them. The language check is off (production after C4) unless a
configuration says `gated`.

**The confirmatory family — Arabic questions, five contrasts against A0, Holm-adjusted (α = 0.05).**

| id | primary | fallback | language check |
|---|---|---|---|
| **A0** (as shipped before C4) | `openalex-ar`, `doaj-ar`, `crossref-en` | — | gated |
| A5 | the same three | — | off |
| A1 | `openalex-en` | `openalex-ar`, `doaj-ar` | off |
| A2 | `openalex-en`, `crossref-en` | `openalex-ar`, `doaj-ar` | off |
| A3 | `openalex-en`, `doaj-en`, `crossref-en`, `arxiv-en`, `springer-en` (the English plan as shipped) | `openalex-ar`, `doaj-ar` | off |
| A4 | A2's primary plus `openalex-ar` | `openalex-ar`, `doaj-ar` | off |

Predictions, stated before any score: **A5 > A0** (the check was discarding useful English works); **A2 and
A3 > A0**; A1 ≈ A2 or A1 < A2 by at most Crossref's contribution; A4 ≈ A2. A contrast that comes out the
other way is reported, and the decision follows §6 regardless.

**The lattice (descriptive, and the input to selection).** Every primary subset of the six `-en` sources
(63) × two fallbacks (`openalex-ar`+`doaj-ar`; `openalex-ar` alone) × check off, plus A0: 127 pages per
query, scored on the pool below.

## 5. Metric, set and pool

Primary: **nDCG@10, fixed depth, ideal = the query's whole graded pool**, on the **reranked** page
(`candidate_ranking.rank` with the hosted reranker over the shipping shortlist of 40, `rank_query`), because
that is the page a student sees and because a reranker can only reorder a shortlist, so the candidate set
matters through it. Secondary: the same on the fused page before reranking, precision@10 at grade ≥ 2, and
the two self-ideal variants. Paired percentile bootstrap, 10 000 resamples, seed `20260919`; the
discipline-clustered interval beside it.

**Analysis set:** a query is scored only if every work pooled for it has a grade (`Grades.incomplete`); no
imputation, ever.

**Pool:** for every query in a set, the union of the top ten of every lattice page (fused) and the top ten of
the reranked page of every configuration in §7's reranked list. Only pairs without a grade are graded.

## 6. Decision rules (D1, D2)

Fixed in advance, applied in this order.

1. **Operational gates (§9) first.** A source that fails an operational gate is removed from the lattice
   before any quality comparison.
2. **Quality frontier.** Let *M* be the configuration with the highest mean reranked nDCG@10 on the Arabic
   set. A configuration is **non-inferior** to *M* if the upper 95 % bound of the paired difference
   (*M* − configuration) is below **δ = 0.02**.
3. **Simplicity.** Among the non-inferior configurations choose the one with the **fewest sources**; ties by
   the lower p90 call latency of its slowest source, then the lower quota burn per query (§9).
4. **Cross-validation.** Steps 2–3 are repeated leaving out one discipline at a time (ten folds). Reported:
   the share of folds selecting the same configuration, and the cross-validated nDCG@10 of the selection
   against A0 — the honest estimate of the selection procedure, since selection and scoring use the same
   queries otherwise. If fewer than 70 % of folds agree, the configuration chosen is the one with the
   highest fold agreement among the non-inferior set, and the disagreement is reported.
5. **Language decision (D1).** English-representation retrieval replaces language-native retrieval as the
   plan for every question language if the chosen configuration is non-inferior to A0 on the Arabic set
   (lower 95 % bound of chosen − A0 above **−0.02**). If a configuration containing an Arabic-native source
   is chosen, it is kept as the *fallback* for a question with no English representation, and as a side
   channel only if it is in the chosen configuration itself.
6. **One provider alone** is acceptable and is chosen whenever step 3 selects it. A fallback provider is kept
   in addition only if §9's capacity gate says the chosen set cannot sustain the target load, or its
   measured availability lower bound is below the availability gate.

## 7. Secondary decisions

- **Reranked list.** A0 (recorded), A5, the configuration chosen by §6 on the fused page, the best of each
  size 1, 2, 3, and A3. If §6's choice on the reranked page differs from the fused-page choice, the reranked
  choice governs and the difference is reported.
- **D4 — the reranker's query.** The chosen configuration is reranked twice: with the student's question and
  with the English representation. Switch to the English representation if the lower 95 % bound of the paired
  difference (English − question) is above 0.
- **D5 — credibility refinement.** Keep ordering by credibility signals only if the lower 95 % bound of
  (refined − unrefined) is at least **+0.005** on the chosen configuration's reranked page; otherwise remove
  it from the ordering (the retraction exclusion is a safety rule and stays).
- **D3 — topic routing.** No provider is routed by discipline unless its contribution in its pre-declared home
  disciplines (PubMed: `medicine_health`; arXiv: `engineering_cs`, `mathematics_statistics`,
  `natural_sciences`; Springer: none) has a lower 95 % bound above **+0.03** over the Arabic and English
  questions of those disciplines together and its overall contribution is not positive. Per-discipline tables
  are descriptive.
- **R1 — replication.** On the 50 Arabic tuning questions, complete-case, nDCG@10 of the OpenAlex list asked in
  English (v1 translated arm) against the list asked in Arabic (v1 `after` arm), from the retained v1 grades.
  Descriptive; it informs no rule.

## 8. The English questions (E)

Completed **only if** after §6 the upper 95 % bound of (best English-question configuration − chosen
configuration) on the 21 fully graded English questions is at least δ — that is, if the data cannot rule out
that the chosen plan is worse for English students by a material amount, which a plan change for them
requires. If triggered, the pool of §5 is graded for the remaining English questions (the lattice's union of
pages, about 2 700 pairs), the analysis is repeated on all English questions, and the rule of §6 step 5 is
applied to English as well. If not triggered the English questions stay at 21 and say so.

## 9. Operational gates and the capacity model

From recorded evidence only (`calls-heldout.jsonl`, including every attempt of every call, so first-attempt
behaviour is not hidden behind the retry passes that completed the sweep):

| Gate | Threshold |
|---|---|
| Availability | lower 95 % Wilson bound of the **first-attempt** measured rate ≥ 0.90 |
| Latency | p90 of the provider's own call time ≤ 4 000 ms (half the 8-second descent) |
| Text | share of returned works with an abstract long enough to support a citation (≥ 300 characters) reported; a provider whose share is below 0.30 is *fallback-only* |
| Capacity | at the **planning target of 10 000 academic queries per day**, sustained, the share of turns on which the provider's pacing policy lets it participate ≥ 0.90; otherwise it is *not sole-capable* and *fallback-only* |

The planning target is the founders' number to change: capacity is reported at 1 000, 10 000 and 100 000
queries per day, and a source's participation share is `min(1, budget / (queries × calls per query))` against
the ceilings in `eulen/knowledge/external/pacing.py`, with calls per query taken from the recorded attempts. A
ceiling that money removes (OpenAlex bills $0.001 a search against a configured daily allowance) is reported
with the cost of lifting it, not as a wall.

## 10. What counts as failure of the design

- Fewer than half the Arabic queries have a page under the chosen configuration that differs from A0's: the
  contrasts cannot separate configurations and the decision defaults to the simplest configuration that
  contains every source with a positive contribution in §6 step 2.
- The reranker degrades on more than 5 % of calls in a run: the affected queries are re-asked once
  (`rank --resume`) and remain missing, not zero, if they degrade again.
- Any ungraded pair on a scored page: the query is excluded (§5), and the count is reported.

## 11. Procedure

```
uv run --env-file .env python -m tools.free_stack_v2 discover --split heldout --arms english   # OpenAlex, DOAJ in English, Arabic questions
uv run --env-file .env python -m tools.free_stack_v2 pool     --split heldout --lattice
uv run --env-file .env python -m tools.free_stack_v2 grade    --split heldout                  # only pairs without a grade
uv run --env-file .env python -m tools.free_stack_rank        --split heldout --lattice        # reranked pages, §7
uv run python -m tools.free_stack_decide --split heldout                                      # writes eval/launch/free-stack-v2/decision.json
```

## 12. Deviations

*(Append-only. Each entry: the date, what differed, why, and which numbers it touches.)*

**L1 — 2026-09-30, the family has 132 pages per query, not 127.** §4 counted the lattice (63 primary
subsets × two fallbacks = 126) plus A0; A1–A5 are named configurations beside it, so the pages scored
per query are 126 + 6 = 132 (`tools.free_stack_lattice.everything`). Touches nothing decided.

**L2 — 2026-09-30, the held-out round's files were closed and the close-out writes beside them.** The
first close-out grades were appended to `grades-heldout.jsonl`, which the round's report had been
computed from; the appended lines were moved to `grades-heldout-close-out.jsonl` and the round's file
restored to the bytes it was published with (sha256 `aaaa72f8…80e0e`, pinned in
`tests/tools/test_free_stack_v2_evidence.py` with the round's ranked, router and pool files). The
`english` arm's 172 call lines were appended to `calls-heldout.jsonl` — the only change to it, tested
— and the round's report reads only the round's arms. The round's reported numbers are unchanged.

**L3 — 2026-09-30, pool files are staged, and a defect in the round's pool was found and closed.** The
round's pool was made under the language check production then had, which hid English works a provider
labelled Arabic (DOAJ's Arabic-journal articles among them); those works are on the ungated pages and
were in no pool file, so they could not be graded and did not show up as ungraded. Twelve such works for
English questions were pooled (`works-heldout-lattice-english-rest.jsonl.gz`) and graded. Pool files
hold only what earlier stages did not; `works-heldout-reranked.jsonl.gz` was written four times as the
reranked pages grew, all before it was first committed.

**L4 — 2026-09-30, the English questions were completed, by reading §8 on the page §5 names.** §8's
trigger was written on "the 21 fully graded English questions" without naming the page. On the fused
page it did not fire (the chosen English configuration *is* the best English configuration). On the
reranked page — §5's primary metric, and the page a student sees — the same 22 questions gave the
chosen plan against the English plan as shipped −0.012 [−0.053, +0.029]: the data could not rule out that
English students were worse off by more than δ, which is what the trigger exists to catch. The whole
pool of the remaining 78 English questions was therefore graded (6 478 pairs, $0.13), and all 100
English questions are scored. Result: +0.0385 [+0.0166, +0.0614] on the reranked page (chosen better),
and +0.134 on the fused page. Touches: the English questions' n (21 → 100).

**L5 — 2026-09-30, D5's rule result was not applied to production.** The rule — keep credibility ordering
only if the lower bound of (refined − unrefined) is at least +0.005 — gave *remove*: the difference is
+0.0008 [−0.0049, +0.0064] on the chosen configuration's reranked page, a null, not a harm. The ordering
is a founder-decided heuristic (`EULEN_UX_BLUEPRINT.md` §12.7, architecture §10.7), outside what was
delegated for this work, and overriding it on a null gains only one database round trip per turn. It is
kept, and the finding is the founders' to act on.

**L6 — 2026-09-30, R1 could not be measured.** The tuning campaign's translated arm reused OpenAlex's
Arabic list (`tools/free_stack_translation.py`); OpenAlex was never asked in English in v1, so its two
lists are identical for all 50 questions. `decision.json` says so and prints no difference.

**L7 — 2026-09-30, the lattice ranking does not record the un-reranked order.** The first 25 lines do;
running the ranking stage twice per triple doubled its cost for an order the replay already gives
(`tests/tools/test_free_stack_replay.py` holds the replay to the real stage on Postgres), so the rest do
not.

**L8 — 2026-09-30, A4's named fallback is not used.** §4 gave A1–A4 the fallback `openalex-ar` + `doaj-ar`.
A4's primary set already contains a measured Arabic-native source for every question, so its fallback is
never consulted, and `decision.json` records `fallback: []`. Production's Arabic-native source is
OpenAlex only (`plans.NATIVE`), because DOAJ is parked.

**L9 — 2026-09-30, the reranked page governed the selection, as registered, and differed from the fused
one.** Phase 1 (fused page) chose `L1:openalex+crossref`; the reranked page chose A4
(`openalex-en`, `crossref-en`, `openalex-ar`), non-inferior set `{A4}`, every leave-one-discipline-out
fold agreeing. §7 says the reranked choice governs, and it does. Reported so the fused-page result is not
mistaken for the decision.

**L10 — 2026-09-30, the four parked providers were tried beside the plan that ships.** The reranked
page showed `L1:openalex+doaj+crossref` (0.5879) ahead of `L1:openalex+crossref` (0.5687), yet the
family held no hybrid with DOAJ, so parking DOAJ rested on a comparison with a configuration that does
not ship. Five configurations were added (`tools.free_stack_lattice.EXTENSIONS`): A4 plus one of
`doaj-en`, `doaj-ar`, `arxiv-en`, `springer-en`, `pubmed-en`, scored by the same rule on the reranked
page. Their pages held only works already pooled, so no pool stage was needed; 28 newly reachable
pairs were graded ($0.0006). Result, 95 scored Arabic questions (L11): A4 0.6567; +arXiv 0.6558;
+DOAJ-en 0.6563; +DOAJ-ar
0.6417; +Springer 0.6419; +PubMed 0.6415. A4 is the best configuration, the non-inferior set is
{A4, A4+doaj-en}, and every leave-one-discipline-out fold chooses A4. No extension is better than
the plan that ships; the decision is unchanged, and the parked providers are parked on evidence about
the plan that ships.

**L11 — 2026-09-30, a page with nothing to rerank is an empty page.** `tools.free_stack_decide`
treated a ranked line with no reranker call as a missing page, so a configuration that returned no
works for one question (`L1:crossref` for three) removed that question from the shared set of every
configuration. A line whose `candidates` is 0 has nothing to rerank by construction; it is the page
the configuration produced, it is empty, and it scores zero. A degraded reranker call is still
missing. The shared set is 95 of 100 Arabic questions because A0's page is the held-out round's own
ranking stage, which the round ran for the 96 Arabic questions whose pools were complete then, and
cannot be re-run under a language check production no longer has.

**L12 — 2026-10-17, the same fusion change reached the close-out's pools and grades.** The rule is
stated in the held-out round's D9: one provider's repeat no longer scores twice, and the fused order
at the reranker's depth consequently changes on 302 of the round's 14 739 recorded ranking triples.
Here it re-derived the staged pools — four rows entered the confirm union and four left it, all of
them the fusion's own consequence — and the four pairs those pools newly require were graded into
`grades-confirm-added.jsonl` (four calls, `real_cost_usd` 0.00011004, recorded in `runs.jsonl`).
Nothing this document decides moves: `decision-confirm.json` is **unchanged**, and
`enrichment-confirm.json`'s selection is **unchanged** — `chosen` stays 500 and its means are
identical — while its provenance digests, `blindspots-confirm.json`'s 35 figures and
`enrichment-confirm.json`'s 15 move by at most 1.1 points. The reranked pages are not re-ranked, for
D9's measured reason: the hosted route does not reproduce its own orders, so a re-run would replace
the close-out's measurement rather than reconcile it.
