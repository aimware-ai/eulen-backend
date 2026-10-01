# Deviations from `FREE_STACK_ENRICHMENT_PREREGISTRATION.md`

Append-only. **The pre-registration itself is not edited**: its fingerprint is recorded by every
output that depends on it, and a test holds the file to the one those outputs name. A deviation is
recorded here, dated, with what it touched.

**D1 — 2026-10-01, depths below 80 cannot be derived, so a narrower grid is measured.** §5.2 said a
depth-`d` page could be derived from the recorded 80-deep order, and that if the derived depth-40
top ten differed from the recorded one on more than 2 % of queries the derivation would not be used.
It differs on 92 % of Arabic and 82 % of English queries (`tools.free_stack_enrichment prefix`, on the
200 A4 pages ranked at both 40 and 80), so by the rule it was written with **the derivation is not
used**. Two things the pre-registration did not know explain it, and both are recorded rather than
worked around:

1. *The shortlist is counted in passages, not works.* `candidate_ranking.rank` hands the reranker the
   first `retrieval_rerank_candidates` **passages** of the fused order, and a work usually yields
   more than one (1.54 on average, 1 to 3, over the 867 ranked lines whose whole candidate list fits
   the shortlist), so "the first `d` candidates of the fused order" was the wrong object. The setting is, and has always been, in passages; every depth in this work
   is too.
2. *The hosted reranker is not deterministic.* For a query with at most 40 passages the 40-deep and the
   80-deep calls are given the same input, and their top tens still differ on a share of queries
   (2 of 14 on A4's pages; reported as `noise_floor` in the output). Any comparison of two depths therefore contains
   run-to-run noise that is part of the per-query variance the bootstrap already measures; it is not
   a bias, but it is why a small gain should not be over-read.

**What replaces §5.2 and §7.1:** the depths are *measured*, on a grid narrower than §7.1's, chosen
from the direction A4's own evidence already points in (§2: Arabic rose from 40 to 80, English fell)
— **Arabic `{40, 60, 80, 120}`, English `{20, 30, 40}`** — each reranked live on the four arrival
states' pages (`rank --enriched` with the variants `depth20`, `depth30`, `depth60`, `depth120` and
`deep` for 80). §7.2's rule is otherwise unchanged and its Holm correction runs over the contrasts of
the new grid (three per language). **§7.4's condition is dropped** — depth 120 is in the Arabic grid
outright, because the 70 → 80 step it was conditioned on can no longer be read. English at 80 is
reported from A4's existing pages only, descriptively. Touches: §5.2, §7.1, §7.2, §7.4, and the
number of reranker calls (about 2 100 against about 600).

**D2 — 2026-10-01, the reranker's latency bound is read at each depth, not at the deepest.** §7.3 read
it "at the largest candidate count recorded (80)"; D1 added 120, and the first run of the analysis
read the bound at the deepest depth of each language's grid, which marked the whole Arabic grid
as over the bound because 120 passages took a p90 of 2.2 s. The faithful reading is that **each depth
must be inside the bound itself**, and `rerank_latency` now reports every depth's p90 and
`depth_section` lets a depth qualify only if its own is within it. Made after seeing that first
output; it can only *remove* a depth from qualifying, and no Arabic depth qualified on the gain
alone (§7.2's corrected test), so it changes no result. Touches: `rerank_latency`, `depth_section`,
the output's `reranker` and `decision` fields.

**What the latencies are.** The enrichment ranking runs were made with eight jobs in parallel against
the hosted route, so the p90s they record (1.2–2.2 s at depths 20–120) **overstate** what one request
sees: the sequential figures are 798 ms at depth 40 on these pages and 868 ms at depth 80 on A4's
(D7 of `FREE_STACK_CORE_S2_DEVIATIONS.md`). They are an upper bound, are labelled so in the output, and
decide nothing here — no depth qualified on the gain — but a depth adopted later on a latency taken
under that load would be adopted on a number that is too high, not too low.
