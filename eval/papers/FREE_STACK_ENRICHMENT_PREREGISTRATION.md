# Best-effort enrichment above A4, and a rerank depth per language — pre-registration

Written and committed 2026-10-01, **before** the pages, grades and rankings this document names were
produced. The founders' decisions it implements are in §1; the rule that chooses each setting is in §6
and §7; nothing below is edited after the first of those artefacts exists — a change is a dated entry
in `FREE_STACK_ENRICHMENT_DEVIATIONS.md`, and the fingerprint of this file is recorded by every output
that depends on it.

## 1. What is being decided

The founders approved (2026-10-01): **(1)** providers that fail the availability gate may enrich A4 as
best-effort sources, A4 remaining the reliable baseline whatever the enrichment does; **(3)** a rerank
shortlist depth per language, including `Arabic = 80 / English = 40` and any other evidence-justified
variant. The vendors' terms (2) are a documentary review, not a measurement (§9). Key rotation (4) is
theirs.

## 2. Facts this work starts from — established, and not measured again

All from `eval/launch/free-stack-v3/decision-confirm.json` and the evidence it is computed from.

- A4 is `crossref-en + openalex-en`, plus `openalex-ar` for an Arabic question. On the sealed set (v3,
  reranked page, nDCG@10, ideal = the query's whole graded pool) it scores 0.533 (Arabic) and 0.619
  (English).
- CORE and Semantic Scholar each fail the availability gate (lower 95 % bounds 0.875 and 0.858 against
  0.90) and pass the latency gate (p90 3.7 s and 1.8 s against 4 s).
- Each, added to A4, **raises** the page in both languages, with every interval above zero (v3, computed
  *before* this pre-registration and reported to the founders): Arabic CORE +0.083 [+0.055, +0.110],
  Semantic Scholar +0.088 [+0.060, +0.117]; English CORE +0.067 [+0.040, +0.094], Semantic Scholar
  +0.075 [+0.040, +0.110]. This work does not re-test those.
- Reranking 80 instead of 40 candidates on A4: Arabic +0.0215 [+0.0036, +0.0407], English −0.0122
  [−0.0252, +0.0003]; the reranker's p90 is 868 ms and 774 ms at 80 against its 3 s timeout (D7 of
  `FREE_STACK_CORE_S2_DEVIATIONS.md`).
- The reranker scores each passage independently (the route answers one score per document, mapped back
  by index — `eulen/knowledge/rerank.py`), which is what §5.2 relies on and §5.2 checks.
- The sealed set has therefore been read for one decision already. **Every v3 result below is a second
  look at it**, which is why the candidates are few and fixed here, §7 corrects for the comparisons made,
  and the held-out set (v2) is used wherever it can corroborate without new live work (§8).

## 3. What is new, and only that

| # | Claim | Why existing evidence does not answer it |
|---|---|---|
| N1 | A4 with **both** CORE and Semantic Scholar present, at depth 40 and 80 | That page was never on the shortlist, so it was never pooled or graded. |
| N2 | Reranking depth under enrichment, and the whole depth curve 20…80 per language | Only A4's own pages were reranked at 80; no page of any enrichment state was. |
| N3 | The **delivery window**: how long the rung waits for enrichment after A4 has finished | The recorded per-cell timings answer it by replay — **no live request**; the analysis is new, the data is not. |

Nothing else is re-run: no provider is asked again, no availability, latency or capacity figure is
re-measured, and A4's, A4 + CORE's and A4 + Semantic Scholar's pages and grades are reused as graded.

## 4. The design being evaluated

**Tiers.** The plan tables gain a third, `ENRICHMENT` (`plans.py`): CORE and Semantic Scholar, each asked
in English, and in Arabic as well for an Arabic question, with the plan entries they already have. A
provider is consulted as enrichment only if the deployment names it in a setting that is **empty by
default** (§9: the founders switch a provider on after its terms are settled) and its own `available()`
holds.

**A unit is a provider.** One enrichment *unit* per provider (its English and, for an Arabic question,
Arabic consultations, started together). A unit contributes **all or nothing**: its lists are fused in
only if every consultation of the unit answered. (Partial units were considered and dropped: they
multiply the pages that would have to be graded by the number of language combinations, for a case — one
language of one provider failing alone — that is rare.)

**Concurrency and the window.** Baseline and enrichment start at the same instant. Let `T_b` be the time
the last baseline provider finished (answered, failed or timed out), `T_e` the time the last enrichment
unit did, and `G` the **grace**. The fan-out ends at `F = min(max(T_b, T_e), T_b + G)`, never later than
the provider share of the turn (4 000 ms). A unit is delivered iff it answered by `F`. Enrichment still
running at `F` is cancelled — and a cancellation is Eulen's impatience, so it is **not** a vendor failure
and does not count towards a provider's failure threshold.

**A4 is the page whenever no unit is delivered**: the fused page is then a function of A4's lists alone,
so its candidates and order are A4's exactly (a property test, not a measurement).

**Depth.** The reranker's shortlist is `d_ar` for an Arabic question and `d_en` for any other, instead of
one number.

## 5. Data

**5.1 Pages.** For each language, the four *arrival states* of the units — none, CORE, Semantic Scholar,
both — are pages of the family already defined (`tools/free_stack_lattice.py`): Arabic
`F:crossref-en+openalex-ar+openalex-en` plus `core-ar+core-en` and/or `semanticscholar-ar+semanticscholar-en`;
English `F:crossref-en+openalex-en` plus `core-en` and/or `semanticscholar-en`. Three of the four exist
and are graded. The new ones, on the sealed set only:

- the **both** page, reranked at depth 40 (Arabic and English): 2 configurations;
- every state's page reranked at depth 80 where none exists (the A4 page exists): 3 per language, 6 in all.

Works newly on a top-ten page are pooled and graded by the grader of record (`grader_digest`, blind to
source), into files of their own (`*-enriched*`) so that every earlier output is reproduced from the pool
it was published with. **Scores in this work are computed over the larger pool, so A4's differ in the
third decimal from `decision-confirm.json` (the ideal grows with the pool — D3 of the CORE/S2
deviations); comparisons are within this work's pool only.**

**5.2 Depths below 80 are derived, not re-run** — and the derivation is checked first. With a
pointwise scorer, the page reranked at depth `d` is the 80-deep reranked order restricted to the first
`d` candidates of the fused order, followed by the rest of the fused order. Before any depth is read from
it, the derivation is applied to depth 40 of every page that was ranked at both 40 and 80 (A4, both
languages, 200 queries) and compared with the recorded depth-40 page. **If the top ten differs on more
than 2 % of queries, the derivation is not used** and depths other than 40 and 80 are not reported (D
entry). Depths above 80 are not derivable; they are run only under §7.4.

**5.3 Delivery replay.** Cell completion times are read from the recorded attempts exactly as
`tools.free_stack_topology.answered_within_policy` reads them (the summed call time of the tries and the
pacing interval between them), with the plan's `attempts`; `T_b` is the maximum over the query's A4
cells. A cell that did not answer ends at its own elapsed time. Only the sealed set is replayed (the
held-out set's arms were asked under a different campaign state).

**5.4 Analysis set.** Per language, the queries with every page §6 and §7 read. No imputation; the
count is reported. Bootstrap: paired, 10 000 resamples, seed 20261002. Intervals 95 % unless a
correction is stated.

## 6. Enrichment and the window

**6.1 N1** — per language, `mean(both) − mean(A4)` at depth 40. Reported with its interval; it is the
quantity the founders' decision rests on.

**6.2 The policy score.** For grace `G` and query `q`, the page scored is the arrival-state page of the
units delivered at `F(q, G)` (§4), at depth 40. Grid `G ∈ {0, 250, 500, 1 000, 1 500, 2 000}` ms.

**6.3 Selection.** A grace is *admissible* iff, in **both** languages, the lower 95 % bound of
`policy(G) − A4` is above zero **and** the 90th percentile over queries of `F(q, G) − T_b` is at most
**500 ms** (about a quarter of OpenAlex's own p90 call time, 1.96 s — the slowest member of A4). Among admissible graces the one with the
highest mean of the two languages' policy means is chosen; a difference under 0.001 is a tie, broken to
the **smaller** grace. **If none is admissible, no enrichment is switched on by default** and the
reason is reported. The 500 ms bound is a judgment of this document, not a measurement; the whole curve is
reported so a founder can choose another point, and the setting is one number.

**6.4 Harm.** Reported, not selected on: the share of queries whose policy page scores more than 0.05
below A4's, per language, and the worst single loss. (The guarantee that A4 is unharmed when nothing is
delivered is structural, §4.)

## 7. Depth

**7.1 Candidates.** `d ∈ {20, 30, 40, 50, 60, 70, 80}` per language, evaluated on the **policy pages** at
the chosen grace (the mixture production would serve), and, descriptively, on A4's pages alone.

**7.2 Rule.** Per language, `d*` is the depth with the highest mean among those whose `d − 40` is
positive with a **Holm-adjusted** two-sided bootstrap `p < 0.05` over the six contrasts of that
language. If none qualifies, `d* = 40`. (One setting per language, chosen on one set: a depth is not
adopted for a gain the correction cannot distinguish from noise.)

**7.3 Latency.** The reranker's p90 at the largest candidate count recorded (80) must stay at or under
half its timeout (1.5 s), as in D7. A depth ≤ 80 is bounded by that figure.

**7.4 Conditional.** Only if `d* = 80` for a language **and** the 70 → 80 step is itself significant
after the same correction, depth 120 for that language is run on the four state pages and read by the
same rule; otherwise depths above 80 are not investigated.

**7.5 Stated, not selected.** The founders named `Arabic = 80 / English = 40`; its result under the rule
is reported whatever `d*` is.

## 8. Corroboration on the held-out set (no new data)

Fused-page `A4 + both − A4` per language from the held-out set's existing grades (`explore-heldout.json`'s
scores, recomputed with intervals). Directional only; it selects nothing.

## 9. Vendors' terms (documentary, not measured)

Semantic Scholar's two published licence texts and CORE's terms are reviewed for attribution,
commercial-use, repackaging, redistribution and termination terms; findings and the founder actions they
require are written into the report (§15) and the operations runbook. **Until a provider's terms are
settled the setting that names it stays empty**, so a key's presence alone never activates a provider.

## 10. What will be reported whichever way it comes out

The prefix check; the depth curves for both languages; N1 per language; the full grace curve with
latency and delivery shares; the harm figures; the chosen grace and depths or the reason for none; the
numbers for `Arabic = 80 / English = 40`; every deviation.
