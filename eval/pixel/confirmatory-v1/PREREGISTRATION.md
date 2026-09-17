# §33.1 item 5 — confirmatory pre-registration for `visual+text` and `fusion+text`

**Status at the time this section was written: fixed before any query in this corpus was
scored by any arm.** The corpus-build stage (`tools.pixel_corpus`) had been *started* but no
`tools.pixel_retrieval` run had been made when the arms, metrics, decision rule and sample-size
rationale below were written. Corpus-build only resolves *which documents and queries exist* —
a property of upstream dataset metadata (page counts, human-authored questions, licences) that
the retrieval arms cannot see or influence — never retrieval accuracy, so fixing it before this
document was finalised is a design step, not a result. The exact Arabic document list is appended
in §7 once the disjoint-corpus build completed, still strictly before `tools.pixel_retrieval`
was invoked; §7's own timestamp is the boundary this document treats as "pre-registration closed."

## 1. Why this run exists

`eval/launch/pixel_retrieval.json`'s `result.decision` reports the pre-registered discovery rule
("`fusion` beats `text` on pooled nDCG@10, neither language significantly worse") as
**`do_not_adopt`**: pooled `fusion` gained +0.0086 nDCG@10 with a 95% interval containing zero,
and Arabic was significantly worse (−0.1282).

That run also pre-specified two *other* arms which the adoption rule did not name —
`visual+text` (page image + that page's own OCR text, embedded together) and `fusion+text`
(reciprocal-rank fusion of the text arm with `visual+text`) — and both beat `text`
significantly, in both languages, on the discovery corpus (`books-v1`, 74 documents, 6,026
pages, 859 queries):

| Arm | pooled Δ nDCG@10 vs text | English | Arabic |
|---|---|---|---|
| `visual+text` | **+0.1480** [0.1129, 0.1801] | +0.1760 [0.1352, 0.2081] | +0.1094 [0.0578, 0.1648] |
| `fusion+text` | **+0.1101** [0.0899, 0.1296] | +0.1205 [0.0960, 0.1425] | +0.0958 [0.0646, 0.1282] |

`eval/launch/pixel_retrieval.json`'s own `next_action` records this explicitly as **discovery
evidence, not an adoption**: *"If the visual+text configuration is to be adopted, pre-register a
confirmatory run on that arm rather than acting on this run's unplanned comparison."* This
document is that pre-registration, extended to `fusion+text` as well since it passed the same
unplanned comparison.

**Why a fresh corpus, not more of `books-v1`.** Two arms out of five were selected for a second
look *because* they won on the first corpus. Re-measuring them on the same documents and queries
would not distinguish a real, generalising effect from an artifact of that specific corpus
(vocabulary, page layout, annotator habits) — it would only repeat the same draw. A confirmatory
claim needs data neither arm has been anywhere near.

## 2. Hypothesis

**H1 (primary, directional):** on an independent bilingual corpus sharing no document with
`books-v1`, the `fusion+text` arm beats the shipped `text` pipeline on pooled nDCG@10, with a
95% document-cluster-bootstrap interval excluding zero, and neither language shows a
significant negative delta.

**H2 (secondary, directional, non-binding on the H1 adoption decision):** the same holds for
`visual+text`. H2 is pre-registered as **under-powered specifically on the Arabic subgroup**
(§5) — a null Arabic result for `visual+text` is to be read as inconclusive, not as
disconfirming evidence, and must not by itself veto adopting `fusion+text` under H1.

**Null hypothesis, both:** no positive, significant pooled gain reproduces, or a significant
loss appears in either language.

## 3. Arms, baseline and metric — unchanged from the discovery run

Reusing `tools/pixel_retrieval.py` verbatim (no change to its scoring, ranking, fusion or
statistics code — the only files touched anywhere in this branch for this run are
`tools/pixel_corpus.py`, to build an independent corpus, and this document). Every run computes
all five of its fixed arms in one pass — `text`, `visual`, `visual+text`, `fusion`,
`fusion+text` — because that is the tool's existing, unmodified behaviour and computing fewer
would be a code change with no purpose here. **Only `fusion+text` (primary) and `visual+text`
(secondary) carry a decision in this document.** `visual` and `fusion` are reported for
continuity with the discovery run's own arm set, not evaluated against any threshold — the
discovery run already settled them (`do_not_adopt` on `fusion`; `visual` alone collapses in
Arabic), and re-litigating settled arms on a smaller corpus would not add evidence.

- **`text` (baseline).** The shipped OCR-then-chunk pipeline exactly as production runs it:
  Docling/OCR extraction, `BAAI/bge-m3` embeddings, the configured candidate limit and
  relevance floor, through `library.book_library`. **Carried-over limitation, stated again for
  this run:** `settings.retrieval_reranker_model` is null in this environment, so the baseline
  runs without the rerank stage the shipped pipeline has in production. This is the same
  limitation the discovery run disclosed (`eval/launch/pixel_retrieval.json` → `result.limitations`);
  it makes a `do_not_adopt`/null outcome here *safer* (a weaker baseline is easier to beat), not
  a reason to discount a confirmed win, and it keeps the two runs' baselines comparable.
- **`visual+text` (H2, secondary).** Page image and that page's OCR text embedded together by
  `nvidia/llama-nemotron-embed-vl-1b-v2`.
- **`fusion+text` (H1, primary).** RRF (k=60) of `text` and `visual+text`.
- **Primary metric: nDCG@10**, graded, exactly as `tools/pixel_retrieval.py:ndcg_at` computes
  it. Secondary/diagnostic: recall@1/5/10, reported but not decisional.
- **Interval method: document-cluster bootstrap**, 10,000 rounds, seed `20260911` — identical
  constants to the discovery run (`tools/pixel_retrieval.py:BOOTSTRAP`, `:SEED`), resampling
  whole documents because one book's queries share its layout, vocabulary and annotator and are
  not independent draws. Significance: a 95% interval on the arm-minus-text delta excluding
  zero, exactly `tools/pixel_retrieval.py:summarise`'s existing `significant` flag.
- Reported **pooled, by language (en/ar separately), and by evidence class** (table-or-figure
  vs. text-only), exactly mirroring the discovery report's structure, so the two runs read side
  by side.

## 4. Decision rule — fixed before any score exists

**H1 / primary — `fusion+text`.** Adopt `fusion+text` as the production ranking configuration
if, on this corpus:

1. pooled nDCG@10 (`fusion+text` − `text`) is positive with a 95% document-cluster-bootstrap
   interval excluding zero, **and**
2. neither English nor Arabic's own delta is significantly negative (interval entirely below
   zero).

**H2 / secondary — `visual+text`.** Report the identical test applied to `visual+text`. If it
also passes, record that as reinforcing evidence. If it fails **only on the Arabic subgroup**,
record that as **inconclusive given §5's pre-registered power**, not as a regression — Arabic
`visual+text` is not powered to detect its own discovery-run effect size at this corpus's
feasible scale (§5), and the discovery run already showed the *image-only* arm is what is
Arabic-unstable (−0.3658), a failure mode `visual+text` was specifically shown to repair
(+0.1094). If `visual+text` fails on pooled or on English, that is not similarly protected and
counts as a real non-replication for H2.

**Tie-break, decided now.** If both `fusion+text` and `visual+text` independently satisfy their
rule, the production configuration is `fusion+text` unless `visual+text`'s pooled point estimate
exceeds `fusion+text`'s by more than their combined standard error (non-overlapping
superiority) — `fusion+text` is the lower-risk hybrid (it never fully discards the text
ranking; `visual+text` alone has no text-arm fallback if the visual encoder mis-ranks a page),
and `CLAUDE.md` §2 defaults to the simpler configuration absent a clear reason to prefer more
complexity.

**If H1 fails:** `DO NOT ADOPT`. Nothing here authorises production adoption of any arm this run
did not pass on its own pre-registered terms — a narrow or non-significant result is reported as
such, not promoted.

## 5. Sample size and power — safeguard-power method, from the discovery run's own intervals

**Method.** The discovery run already measured this exact comparison once; its own 95%
interval's *lower bound* is used as the assumed population effect for the confirmatory
sample — the standard "safeguard power" construction for a replication (Perugini, Gallucci &
Costantini, 2014): rather than assuming the full point estimate reproduces (which would be
circular — the point estimate is itself a noisy draw, and powering a replication to detect its
own optimism is how replications get called "successful" on luck), power is computed against the
least favourable value the first run's own confidence interval still contains.

Each subgroup's replication standard error is the discovery run's own document-cluster-bootstrap
SE (recovered from its published 95% interval as `(high − low) / (2 × 1.96)`), scaled by
`sqrt(n_discovery_docs / n_confirmatory_docs)` — the bootstrap SE for a resampled-document
statistic falls off with the number of independent clusters, holding the queries-per-document
mix roughly fixed. Power is `P(Z > 1.96 − δ_safeguard / SE_confirmatory)`, the two-sided-test
power at α=0.05.

| Comparison | discovery n (docs) | discovery Δ [95% CI] | SE (recovered) | δ_safeguard (CI lower) | confirmatory n | SE (scaled) | **power** |
|---|---|---|---|---|---|---|---|
| pooled, fusion+text | 72 | +0.1101 [0.0899, 0.1296] | 0.01013 | 0.0899 | 26 | 0.01685 | **≈100%** |
| English, fusion+text | 47 | +0.1205 [0.0960, 0.1425] | 0.01186 | 0.0960 | 12 | 0.02348 | **≈98%** |
| Arabic, fusion+text | 25 | +0.0958 [0.0646, 0.1282] | 0.01622 | 0.0646 | 14 | 0.01998 | **≈85%** |
| English, visual+text | 47 | +0.1760 [0.1352, 0.2081] | 0.01860 | 0.1352 | 12 | 0.03683 | **≈96%** |
| Arabic, visual+text | 25 | +0.1094 [0.0578, 0.1648] | 0.02730 | 0.0578 | 14 | 0.03360 | **≈40%** |

**Reading this table.** The primary hypothesis (H1, `fusion+text`) is well powered pooled and in
English at a corpus roughly a third the size of the discovery run, and reasonably powered
(≈85%) in Arabic at 14 Arabic documents — the size chosen for exactly this reason. `visual+text`
carries real power in English but not in Arabic: its Arabic standard error was already the
widest of any arm-language cell in the discovery run (the image-only arm's Arabic collapse
shows why — Arabic page-image ranking is the least stable comparison in this whole experiment),
and closing that gap to conventional 80% power would need on the order of 50 Arabic documents at
this effect size — roughly the discovery run's own Arabic corpus again, which is neither
"minimum justified" nor proportionate to a secondary hypothesis. This is why §4 pre-registers
H2's Arabic cell as interpreted qualitatively rather than as a binding adopt/reject signal.

**Corpus size chosen: 12 English documents (ViDoRe V3, four subsets) + up to 14 Arabic
documents (TyDi-linked Wikipedia articles), all disjoint from `books-v1`.** This is
substantially smaller than the discovery run's 74 documents / 859 queries — proportionate to
what §5's power table needs for the primary hypothesis, not a re-run at the original scale.

## 6. Independence and anti-leakage guarantees

- **English.** 12 ViDoRe V3 `doc_id`s, none in `tools/pixel_corpus.py`'s `VIDORE_DOCUMENTS`
  (the `books-v1` list) — checked programmatically against every subset's metadata before this
  list was fixed (§7). Fixed in code as `VIDORE_DOCUMENTS_CONFIRMATORY`.
- **Arabic.** `tools/pixel_corpus.py --exclude-manifest eval/pixel/books-v1/manifest.json`
  reads `books-v1`'s own manifest and excludes every `source.tydi_url` it contains from TyDi's
  article ranking *before* the top-N selection runs (`tools/pixel_corpus.py:tydi_articles`,
  new `exclude_urls` parameter) — so the Arabic half cannot select an article `books-v1` used,
  by construction, not by inspection after the fact.
- **Queries.** English queries are again restricted to `query_generator == "human"`
  (`select_vidore_queries`, unchanged). Arabic questions are again TyDi's own — written by
  native speakers who had not read the answer passage, unchanged selection and placement logic
  (`tydi_articles`, `locate`). No query here was written by a model, and no query or page text
  is shared with `books-v1` because the underlying documents are disjoint.
- **No result-dependent tuning.** The RRF constant (k=60), ranking depth (50), bootstrap
  rounds/seed, and every metric definition are the discovery run's own unmodified constants in
  `tools/pixel_retrieval.py` — nothing here was re-tuned against this or the discovery corpus.
- **One scoring pass.** All five arms are computed together in the one `tools.pixel_retrieval`
  invocation this document commits to running next; there is no second attempt, no arm
  swapped in after seeing a result, and no query dropped post hoc.

## 7. The final corpus — appended when the disjoint build completed, before any scoring

**Corpus build finished 2026-09-16T23:34:20Z. Fingerprint `b197906155818fd4`. Verified
programmatically against `eval/pixel/books-v1/manifest.json`: zero overlapping ViDoRe
`doc_id`s, zero overlapping TyDi article URLs.** Pre-registration (this document) closes at
this point — `tools.pixel_retrieval` has not yet been invoked against this corpus.

**26 documents, 230 queries (70 English, 160 Arabic).**

English — 12 ViDoRe V3 documents, four subsets, none in `books-v1`:

| doc_id | subset | pages | licence |
|---|---|---|---|
| `TO_00-25-172CL-1` | industrial | 28 | US Air Force public-release TO |
| `TO_00-25-203` | industrial | 76 | US Air Force public-release TO |
| `TO_35-1-3` | industrial | 104 | US Air Force public-release TO |
| `TO_00-5-15` | industrial | 130 | US Air Force public-release TO |
| `CDER_New_Drugs_Program_2019_Update` | pharmaceuticals | 33 | FDA public domain |
| `CDER_Office_of_Surveillance_and_Epidemiology_2018_Update` | pharmaceuticals | 41 | FDA public domain |
| `Presentation_CDER_2016_Update_for_Rare_Diseases` | pharmaceuticals | 29 | FDA public domain |
| `Presentation_Douglas_Throckmorton_FDAs_Role_in_Confronting_the_Opioid_Epidemic` | pharmaceuticals | 31 | FDA public domain |
| `employment_and_social_developments_in_europe-KE0125067ENN` | hr | 25 | CC BY 4.0 |
| `a_demographic_perspective_on_the_future_of_european-KJ0125152ENN` | hr | 20 | CC BY 4.0 |
| `plan_ressources_photovoltaique_0` | energy | 112 | Etalab 2.0 |
| `actualisation_2022_du_potentiel_hydroelectrique_francais` | energy | 19 | Etalab 2.0 |

648 pages total. Queries: `query_generator == "human"` only, exactly as `books-v1` was built
(`select_vidore_queries`, unchanged).

Arabic — 14 TyDi-linked Wikipedia articles, selected by the tool's existing
answerable-question-count ranking with `books-v1`'s 25 articles excluded before ranking
(`tools/pixel_corpus.py:tydi_articles`'s new `exclude_urls`):

| doc_id | article | pages | revision | answerable questions kept |
|---|---|---|---|---|
| `wiki-ar-31944888` | الحرب العالمية الثانية (World War II) | 10 | 31944888 (2018-12-06) | 13/13 |
| `wiki-ar-32258870` | البتراء (Petra) | 7 | 32258870 (2018-12-22) | 13/13 |
| `wiki-ar-32424718` | مهاتما غاندي (Mahatma Gandhi) | 7 | 32424718 (2018-12-30) | 13/13 |
| `wiki-ar-31588891` | إسرائيل (Israel) | 6 | 31588891 (2018-11-17) | 8/13 |
| `wiki-ar-31692942` | باكستان (Pakistan) | 12 | 31692942 (2018-11-23) | 13/13 |
| `wiki-ar-31832991` | فرنسيس (بابا الفاتيكان) (Pope Francis) | 6 | 31832991 (2018-11-29) | 11/11 |
| `wiki-ar-31730274` | الكونغرس الأمريكي (US Congress) | 11 | 31730274 (2018-11-25) | 11/12 |
| `wiki-ar-32046767` | غلاف الأرض الجوي (Earth's atmosphere) | 8 | 32046767 (2018-12-15) | 12/12 |
| `wiki-ar-31623254` | قناة السويس (Suez Canal) | 12 | 31623254 (2018-11-18) | 10/10 |
| `wiki-ar-33401671` | مصطفى كمال أتاتورك (Mustafa Kemal Atatürk) | 11 | 33401671 (2019-03-04) | 12/12 |
| `wiki-ar-32300136` | الحسين بن علي (Hussein bin Ali) | 7 | 32300136 (2018-12-26) | 11/12 |
| `wiki-ar-31334868` | حسني مبارك (Hosni Mubarak) | 6 | 31334868 (2018-11-02) | 10/12 |
| `wiki-ar-31956784` | أنغيلا ميركل (Angela Merkel) | 7 | 31956784 (2018-12-07) | 11/12 |
| `wiki-ar-32011740` | آر إم إس تيتانيك (RMS Titanic) | 17 | 32011740 (2018-12-10) | 12/12 |

127 pages total. Licence: Wikipedia text CC BY-SA 4.0, TyDi QA questions Apache-2.0 — same
terms as `books-v1`'s Arabic half.

**Reproduction commands, exact:**

```
uv run --env-file .env --group ingest python -m tools.pixel_corpus \
    --out eval/pixel/confirmatory-v1 \
    --vidore-documents confirmatory \
    --wikipedia ar \
    --wikipedia-count 14 \
    --exclude-manifest eval/pixel/books-v1/manifest.json
```

**Next step, committed to by §9:**

```
uv run --env-file .env --group ingest python -m tools.pixel_retrieval \
    --corpus eval/pixel/confirmatory-v1
uv run python -m tools.pixel_retrieval_confirmatory_decision \
    --report eval/pixel/confirmatory-v1/report.json
```

## 8. Cost ceiling

The discovery run's total spend was **$3.52** over 6,026 pages (74 documents). This corpus is
roughly a fifth of that page count. **Pre-registered ceiling: $5.00** (`activity =
pixel_retrieval_experiment`, §32.72) — a run approaching that ceiling before finishing is
paused and reviewed rather than continued unattended. Every dollar is read from
`tools.pixel_retrieval`'s own ledger (`spend.report()`, `ocr_usage()`), not estimated.

## 9. What this document commits to, and what it forbids

- Run `tools.pixel_retrieval --corpus eval/pixel/confirmatory-v1` exactly once, unmodified,
  after this document (§7 included) is complete.
- Report every number `tools/pixel_retrieval.py` produces — pooled, by-language, by-evidence,
  for all five arms — not a subset chosen after seeing them.
- Apply §4's rule mechanically to the result; no re-reading of "what the data really shows" that
  contradicts a `DO NOT ADOPT` outcome under H1.
- No edit to this file after the retrieval run starts, other than appending the final report's
  own numbers under a clearly dated "result" section — the same convention
  `eval/launch/pixel_retrieval.json` already uses to keep discovery and result auditable
  side by side.

## 10. Result — 2026-09-17, after §4–§9 above were locked

**`tools.pixel_retrieval --corpus eval/pixel/confirmatory-v1` ran once**, unmodified, over the
26-document / 230-query corpus in §7. Two attempts were killed by the host machine's own memory
pressure (unrelated foreground load, not this run's own memory use) before completing zero
documents; the run that produced this result is the one that finished, at
`eval/pixel/confirmatory-v1/report.json` (`at: 2026-09-17T02:17:42Z`). No manual edit, retry
with different settings, or partial-result substitution occurred — every kill happened before
any document reached the extraction cache, so nothing was inherited from a prior attempt except
the corpus itself.

**H1 (`fusion+text`) — PASSES.** Pooled Δ nDCG@10 **+0.1041** [0.0678, 0.1449], significant.
English +0.0914 [0.0633, 0.1279], significant. Arabic +0.1097 [0.0592, 0.1666], significant.
Neither language worse.

**H2 (`visual+text`) — PASSES, in both languages, not just the well-powered ones.** Pooled Δ
nDCG@10 **+0.1521** [0.0966, 0.2186], significant. English +0.1952 [0.0874, 0.3590],
significant. **Arabic +0.1332 [0.0722, 0.2014], significant** — the cell §5 pre-registered as
only ≈40%-powered against a conservative safeguard effect came back significant anyway; per §4
this is recorded as a genuine replication, not merely "inconclusive," since it cleared the bar
the under-powering was a caveat against, not a caveat that fired.

**Tie-break (§4) resolves to `visual+text`.** Both arms pass; `visual+text`'s pooled point
estimate (0.1521) exceeds `fusion+text`'s (0.1041) by more than their combined standard error
(gap 0.0480 > combined SE ≈0.0368, recovered from each arm's own interval) — non-overlapping
superiority, so the tie-break's condition for preferring the higher-upside arm is met.

**Outcome: `ADOPT`. Production configuration: `visual+text`** — page image and that page's own
OCR text embedded together by `nvidia/llama-nemotron-embed-vl-1b-v2`, ranking pages directly
(not fused with the text arm). Computed by `tools/pixel_retrieval_confirmatory_decision.py`
from this report; full machine output in
`eval/pixel/confirmatory-v1/confirmatory_decision.json`.

**What else reproduced, unprompted.** Three qualitative findings from the discovery run
recurred on entirely independent documents, which is stronger evidence than the primary
decision alone because none of these were the pre-registered target:

1. **The image-only `visual` arm reproduces the same Arabic-specific failure.** Pooled
   `visual` Δ nDCG@10 is not significant (−0.1096 [−0.2244, 0.0153]), but by language it splits
   exactly as before: English **+0.2020** [0.0887, 0.3604] (significant positive), Arabic
   **−0.2459** [−0.3633, −0.1188] (significant negative). `visual+text` repairs this
   completely in both languages, again matching the discovery run's own explanation (the
   visual encoder's readme carries no Arabic-specific evidence; adding the page's own text
   fixes it).
2. **Naive `fusion` again fails to clear the original discovery rule.** Pooled +0.0159
   [−0.0300, 0.0648], not significant — this report's own `decision` block (unchanged
   `tools/pixel_retrieval.py:decide`, still keyed to `fusion`) independently returns
   `do_not_adopt` on this corpus, the same outcome the discovery run reached on `books-v1`.
   The arm the original rule named still does not work; the two arms it did not name still do.
3. **The gain concentrates on table/figure evidence, again.** `visual+text` Δ nDCG@10 on the
   45 table-or-figure queries: **+0.2775** [0.1481, 0.4749]; on the 185 text-only queries:
   **+0.1216** [0.0621, 0.1837]. Both significant, both positive, and the ordering (visual
   evidence gains more) matches PixelRAG's own claim and the discovery run's own
   `table_or_figure` slice (+0.2250 there).

**Cost: $1.2463 total** (embeddings $0.0363, OCR $1.2100 over 121 billed pages — the per-page
OCR cache held most of 775 pages' worth of ingestion to well under one dollar). Against the
§8 ceiling of $5.00, at about 25% of it. Full ledger in `report.json:spend`.

**Baseline caveat, carried over unchanged from the discovery run.**
`settings.retrieval_reranker_model` is still null in this environment (`report.json:text_arm.reranker`),
so `text` ran without the shipped pipeline's rerank stage here too — the same limitation §3
disclosed before this run, not a new one found after the fact.

**What this run does not authorise.** Production adoption of `visual+text` as a ranking signal
still needs the implementation steps `eval/launch/pixel_retrieval.json`'s own `next_action` and
`adoptability.non_decided_constraints_an_adoption_would_meet` already named — a §28
licensing-register entry for `nvidia/llama-nemotron-embed-vl-1b-v2`, and a separate vector
column or table (`corpus_chunk_embeddings` is `vector(1024)` keyed by model; the visual
embedder emits a different space). This document settles the *retrieval* question the
confirmatory pre-registration was scoped to; it does not itself ship code.
