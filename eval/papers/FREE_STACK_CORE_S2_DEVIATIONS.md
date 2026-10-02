# Deviations from `FREE_STACK_CORE_S2_PREREGISTRATION.md`

Append-only. **The pre-registration itself is not edited**: its fingerprint is recorded by the
shortlist, the exploration scores and the decision, and a test holds the file to the one the shortlist
froze against. A deviation is recorded here, dated, with what it touched.

**D1 — 2026-10-01, CORE's `id` is a number, and its lists were wrong until it was read as one.**
`providers/core.py` read identifiers with `text_field`, which returns only strings; CORE sends its own
`id` as an integer. A work without a DOI therefore had no identifier and was dropped — between a quarter and three
fifths of a live page of twenty for English searches, and nearly all of it for searches in Arabic
(1 of 20 and 3 of 20 kept in two of the live searches made that day). The fixtures had used string ids, so the unit tests passed. Found by comparing records
returned with records kept; fixed (`_identifier`) with a test that uses the numeric shape.
The held-out set's CORE cells, recorded before the fix, were asked again (`discover --redo core`,
added for the purpose): the old events remain in `calls-heldout.jsonl`, the later ones are the cells,
and `tools.free_stack_topology.current_events` leaves the superseded ones out of the operational
record. The sealed set was asked with the corrected code from the start. Touches: CORE's held-out lists.

**D2 — 2026-10-01, Semantic Scholar answers "no hits" without a `data` key.** `{"total": 0, "offset": 0}`
was raised as a malformed response, so 14 Arabic questions whose conjunction matched nothing were
recorded as failed cells. Read as the empty answer it is, with a test; the cells were asked again
(`--retry-unmeasured`). Touches: 14 held-out cells, later 14 sealed-set ones asked with the fix.

**D3 — 2026-10-01, the absolute scores are not those of the C4 close-out.** nDCG@10's ideal is the
query's whole graded pool, and the pool grew by 4 609 + 3 997 works on the held-out set when the new
sources' pages were pooled and graded. A4's Arabic fused page, 0.437 in C4, is 0.384 in this pool and
0.369 in the final one — the same page, a larger ideal. **Comparisons are valid within a pool, and every
table in this work is computed against one pool.** Grading everything the decision reads cost under
a dollar.

**D4 — 2026-10-01, the pre-registration's §2 headroom finding was biased in the direction it
stated, and is corrected.** §2 reported that every source ever recorded could raise the fused
ceiling by only 0.03 (English) to 0.05 (Arabic) and concluded that the headroom was in ranking. The
pool that figure came from had been built from the old providers' pages, so a relevant work only a new
provider returns was invisible to it — the bias §2 named. With CORE and Semantic Scholar pooled, the
held-out set's ceiling for Arabic questions is 0.760 for A4's own sources and **0.982 for every recorded
source** (English 0.816 against 0.960): the sources are worth about 0.22 and 0.14, more than the ranking
headroom the old pool left. The conclusion §2 drew from the old pool was wrong, and the new providers
are what showed it. (On the sealed set the same figure is 1.0 by construction — its pool is the
shortlist's pages — and is not reported.)

**D5 — 2026-10-01, the English shortlist holds one configuration the held-out set never reranked.**
§8 closes the English shortlist under the Arabic one: the English half of an Arabic shortlist member is
shortlisted whether or not it was in the English screening set. One such half (`arxiv-en + core-en +
crossref-en + doaj-en + openalex-en + semanticscholar-en`) has no held-out reranked score. It is scored
on the sealed set like the others. Touches: nothing decided.

**D6 — 2026-10-01, Springer's daily allowance ran out during the sealed-set discovery.** 101 of its
cells were skipped by the campaign's circuit and were asked again after the UTC day turned (`--retry-
unmeasured`). Springer is parked and was in the sealed shortlist only as a single-source reference.

**D7 — 2026-10-01, the rerank-depth experiment ran on the chosen plan alone.** §10 asks it of "the chosen
plan (and A4)"; the chosen plan is A4. Result on the sealed set: depth 80 against 40 is **+0.0215**
[+0.0036, +0.0407] for Arabic and **−0.0122** [−0.0252, +0.0003] for English, with the reranker's p90 at
868 ms and 774 ms. §10 requires a gain in both languages, so the depth stays at forty. The finding —
that a deeper shortlist helps Arabic questions and not English ones — is recorded for the founders;
a per-language depth is a language-conditional setting, which the plan's principle does not provide.

**D8 — 2026-10-01, a descriptive analysis was added to the decision.** §11 promises what the rule would
have chosen with the gates waived; `tools.free_stack_topology.waived` computes it and is labelled as
descriptive. It does not choose.
