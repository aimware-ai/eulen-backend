# §33.1 Item 6 — Final Report

**Disposition: CLOSED.** No remaining blocker. Elicit is not retained as a candidate or a blocker anywhere.

---

## 1. What Exa actually is

An independent web-scale search index (claimed 1.4T URLs / 100B pages, Aug 2026) sold pay-as-you-go for programmatic retrieval. Surfaces: `/search`, `/contents`, `/findSimilar`, `/answer`, `/agent/runs`, `/monitors`, `/batches`, Websets. Six search modes (instant→deep-reasoning), six result categories, includeDomains/excludeDomains (1,200 entries, wildcards), published-date filtering. SOC 2 Type II; publicly-viewable DPA with EU SCCs.

Verified interactively vs. documented — full record in `eval/papers/exa-probes.json`, every entry labelled.

**Corrections I made to my own first reading, both material:**

- `entities` (DOI, citationCount, referenceCount, authors, abstract) is returned for `category: publication` — but only when a contents block is requested, an undocumented coupling, and only for results Exa has resolved to a library entity. My first probe concluded "never returned"; that was wrong and is corrected in the record.
- `venue` does not exist in the publication entity schema, though the docs advertise "authors, venue, and citations". Measured resolution: 79% of Exa's works carried a DOI.

**Unsupported marketing:** the "structured metadata like authors, venue, and citations" claim is partly borne out and materially overstated. "Many languages" is unquantified — there is no language parameter at all.

**Defect observed in Exa:** a publication search returned `preview-www.nature.com/...` — a staging hostname, not canonical. Reproduced in the playground.

---

## 2. Methodology and evidence

Pre-registered in `eval/papers/PREREGISTRATION.md` before any score existed: arms, identity rule, grader, metrics, decision rule, power, and what "material" means (95% paired bootstrap interval excludes zero; 10,000 resamples, seed 20260918).

100 bilingual queries × 5 arms → 4,213 works graded 0–3 by the production model, provenance-blind. Canonical dedup: DOI → PMID → PMCID → arXiv → normalised URL.

Arabic grader validated first. I drew 40 Arabic pairs and scored them before the grader ran (the file records `drawn_before_grading: true`). Binary agreement 0.85 vs. the 0.70 floor.

**Evidence:** `eval/launch/exa_vs_firecrawl.json`, `exa_websearch_arm.json`, `exa_jordan_probe.json`; `eval/papers/{PREREGISTRATION.md, grades-v1.jsonl, rater-v1.json, accessibility-v1.json, exa-probes.json}`.

---

## 3. Results

Pooled relative recall@10 / precision@10 (Exa · Firecrawl · free stack):

|            | EN recall | AR recall | EN prec. | AR prec. |
|------------|-----------|-----------|----------|----------|
| Exa        | 0.483     | 0.547     | 0.879    | 0.719    |
| Firecrawl  | 0.321     | 0.392     | 0.664    | 0.553    |
| Free stack | 0.177     | 0.070     | 0.158    | 0.071    |

Unique relevant works beyond the free stack, per query:

|           | English            | Arabic             |
|-----------|--------------------|--------------------|
| Exa       | +8.46 [8.04, 8.86] | +7.06 [6.20, 7.84] |
| Firecrawl | +6.48 [5.54, 7.40] | +5.42 [4.44, 6.32] |

McNemar p < 1e-12 throughout. Exa beats Firecrawl: +0.162 EN [+0.085, +0.246], +0.155 AR [+0.021, +0.283] — separated, but the Arabic interval nearly touches zero.

**Passages (S1) — the decisive Firecrawl finding.** Exa returns highlights on 100% of results (987/987). Firecrawl's `read_paper` yields a passage on 18.9% of papers asked; passages exist only where a parsed full text does. Since `PaperPassageSource` keeps only passages, the rung is EMPTY on ~2 turns in 3 (EN 0.36, AR 0.34).

**Metadata (S2):** Firecrawl returns no locator URL at all — identifiers only. Exa: 20.5% of results have no resolvable identifier.

**Accessibility (S3), Unpaywall, 120/arm:** free stack 90% open · Exa 60% (18 closed, 24 unidentifiable) · Firecrawl 49% (42 closed). §10.7's stack is OA-only by decision.

**Latency p50/p95 (ms):** Exa 1039/1813 EN, 1054/10930 AR · Firecrawl 2429/3681 · free stack 4210/15661. Zero errors from both vendors.

**Cost, measured not estimated:** Exa $0.007/call = $6.58 per 1,000 academic-eligible turns at Eulen's own 0.94 consultations/turn — ~140 turns against Idle's entire $1.00 COGS ceiling, on one rung. Firecrawl consumed 0 of 1,000 credits across 500 research calls. Total run: $1.965 Exa, $0.0789 grading, $0 Firecrawl.

**S6 — Exa as a web-search provider vs. Brave:** every interval contains zero (rung_yield −0.06 [−0.16,+0.04] EN, 0.00 AR). Brave better on Arabic language match (0.976 vs 0.890) and cheaper. Item 7 stays closed.

---

## 4. Legal, commercial, privacy

- ToS §4.2(a) bars reproducing/displaying information obtained through the Services except as expressly permitted — on its face reaching §10.10's shared cache and showing passages to students. No Exa API-terms document carves this out, unlike Elicit's.
- ToS §5.4 points at a literal `[LINK]` where the DPA belongs. The DPA's own subprocessor URL redirects to a page with no subprocessor list.
- DPA protections trigger on EU/UK or US privacy law. Jordan is neither.
- Privacy: "Query Data is used to improve our products and technology, including by training and fine-tuning models"; Trust Centre: "On default plans, we use anonymized data..." ZDR is Enterprise-only. For Eulen the query is a student's own question.

---

## 5. Recommendation

- **Exa — DO NOT ADOPT on the academic rung.** It won the recall measure decisively and loses on three things the measure doesn't price: $7/1k vs. free, 60% vs. 90% OA-eligibility, and query training. Price alone returns this to you under §33.1's own bound. If you want it: Enterprise + ZDR, written permission for the cache and passage display, and a re-run economics envelope.
- **Firecrawl — keep it as infrastructure** (`/scrape`, `/search`, `/map`, `/parse`, changeTracking); do not keep §10.9's `read_paper` rung in its current shape. The cheap fix is in our code: stop discarding `search_papers`' titles, abstracts and identifiers.

The finding worth more than the verdict: the free stack's precision@10 is 0.158 EN / 0.071 AR — roughly one relevant work in fourteen in Arabic. Both vendors look strong largely because the incumbent is weak.

---

## 6. Defects found

| Defect | Status |
|--------|--------|
| OpenAlex unreachable on every Arabic question — our query shape sends the full sentence to a parameter requiring all terms to match. Arabic full question → 0 results at every filter; two-word phrase → 116. English survives, which is why it never surfaced | Reported, not fixed — query construction for a [DECIDED] source is a design decision, not a one-liner. Bounded with a labelled diagnostic arm so it couldn't corrupt the conclusion |
| OpenAlex keyless pool exhausted mid-run (429 Insufficient budget) after ~80–90 searches; all 50 Arabic queries unanswered | Measured; bears on item 9. Baselines scoped to answered queries and the gap reported |
| My own `key_from_url` missed arXiv/PubMed URLs | Fixed + regression-tested; re-keying applied on read. Moved 3 keys |
| Metadata block measured my harness, not the vendors (DOI/authors) | Fixed — DOI now derived from the canonical key; authors/venue marked `not_carried_by_eulen` rather than scored as vendor zeros |

---

## 7. Limitations (7 recorded in the report)

Most important: the grader is one-directionally stricter than me (rater higher on 11/40, grader on 1). Absolute recall levels are understated — but one grader saw all arms in one blind pool, so the comparison is unbiased; read the differences, treat the levels as a floor.

Also: no OpenAlex-inclusive Arabic baseline exists in this run; queries are study questions, authored not sampled; accessibility is sampled; Firecrawl's Arabic figures bypass a production short-circuit (and show the "no Arabic coverage" claim understates it).

---

## 8. Changes made (nothing committed, nothing pushed)

Registers reconciled: §33.1 item 6 rewritten and closed; §33.2 item 1 closed, item 2 un-blocked; §10.8 rewritten as Elicit — removed (preserving the two rulings that outlived it, which now also exclude Exa's `/answer`); §10.9 corrected with measured numbers; hierarchy, plan and OPERATIONS updated.

New: 4 tools, 25 tests (all pass), pre-registration, 5 evidence files. Lint, format and `mypy --strict` clean.

`eval/papers/raw-v1.jsonl` is gitignored — it holds Exa's returned text verbatim, which ToS §4.2(a) reaches, and it's 13 MB. Same judgment item 7 applied to Brave's URLs.

Two notes: the `ElicitProvider` module, its setting and pacing row are now dead code — I've recorded that as a named follow-up rather than ripping it out inside an evaluation task. And a `tests/eulen/accounts/` run I kicked off showed 407 passed / 242 errors — that's the local Postgres on port 55433 not running, not my docstring edit.
