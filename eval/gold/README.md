# The retrieval gold set (§10.13, §32.45)

This directory holds the versioned evaluation set §10.13 requires. `v2` is the current
version; `v1` is kept beside it as the historical record. A change that alters what a metric
*means* becomes a new version directory rather than an edit that makes yesterday's score
incomparable with today's. Adding pairs to an existing version is expected — that is what
"grown when a production failure reveals a gap the set did not cover" means.

`v2` differs from `v1` by one pair. `ar-065` — a study of the novel *Dilmazad* — is **Persian,
not Arabic**, and DOAJ's journal-level language filter had declared its journal Arabic. It was
counted as one of `v1`'s 106 Arabic pairs, so every Arabic per-language mean and the Tier-2
`answer_relevancy` population were measured with a Persian sample in them. Removing it is what
makes `v2` a new version rather than an edit to `v1`: it moves the Arabic means and the
thresholds that were calibrated over them, and `v1`'s numbers stay reproducible against `v1`.

Run it with:

```
uv run python -m tools.retrieval_eval --tier 1     # every merge, zero inference
uv run python -m tools.retrieval_eval --tier 2     # nightly and per release candidate
```

## Files

| File | What it holds |
|---|---|
| `manifest.json` | The version, what the set is, and the thresholds **Tier 1 and Tier 2** gate on — for Tier 2 the four quality floors and `tier2_min_coverage`, the smallest share of a metric's eligible samples that must be scored (0.90, per language and metric; founder decision, 2026-10-19) and `tier2_min_retrieval`, the smallest share of a language's samples that must have retrieved a passage (0.78; founder decision, 2026-10-20) |
| `corpus.jsonl` | One document per line, with its chunks, its real source and its licence |
| `pairs.jsonl` | One labelled query per line: the query, its relevant chunks, and a verbatim supporting quote |
| `judge_agreement.json` | Written by the Arabic judge validation (§32.45) only when the measured rate reaches 0.70. Tier 2 refuses to score Arabic while it is absent, or while the recorded rate is below 0.70. **`v2` has none for its current answers, so Arabic Tier 2 is refused.** The 2026-10-22 answers measured 0.8438, against a blind AI evaluator, not a person; the 2026-10-21 ones 0.7438, the 2026-10-20 ones 0.6813 and the 2026-09-09 ones 0.8688. All four are archived under `v2/validation/`, not substituted. **The `v1` file predates the `embedding_model` field** (added at B6, 2026-10-03, when the judge was pinned to the model it was validated on); the 2026-09-09 measurement it summarises was on `BAAI/bge-m3`, recorded beside it in `v1/validation/judge_scores.json` and `v1/validation/generation.json`, and documented in `evaluation/relevancy.py`'s calibration |
| `answers.jsonl` | Answers produced by a real generation pass, for Tier 2 to judge. Written by `tools.gold_answers`. **Committed**, because the published agreement rate cannot be recomputed without the samples it was measured over. `v2`'s was regenerated on 2026-12-12, all 211 pairs (`v2/validation/generation.json`; the earlier generations' records are in `v2/validation/archive-*/`, and the unfinished one of 2026-12-16 is in `v2/validation/partial-2026-12-16/`); regenerating it again starts the judge validation over |
| `validation/` | The Arabic judge validation's raw evidence — both raters' per-judgment scores, the sheet they scored, the brief they scored against, the agreement arithmetic, how the answers were generated, the evaluator audit, and the records of earlier generations with their validations (`archive-*/`). The current answers hold only `generation.json`, its logs (`generation-run/`) and the unrated evidence-judgment sheet (`claims/`) |

## Versions

| Version | Set | Relationship |
|---|---|---|
| `v1` | 212 pairs (106 English / 106 Arabic), 216 documents | Historical. Holds `ar-065`, the Persian pair that was mislabelled Arabic. |
| `v2` | 211 pairs (106 English / 105 Arabic), 215 documents | **Current.** `v1` with `ar-065` removed (C2). |

**The split is balanced to within one pair, not exactly equal.** §22.1 makes the two languages
equal in the product, and §10.13 asks for a set that is "half English and half Arabic"; both
still hold for 106 against 105, and both languages are measured at full weight. Restoring an
exact 106/106 would have meant either fabricating a replacement pair or discarding a valid
English pair, so the set keeps the imbalance the removal created and states it here. The
alternative — leave the Persian pair in and keep the count even — would keep a non-Arabic
sample inside every Arabic mean, which is the defect, not the fix.

## What v2 is

- **211 real query/relevant-chunk pairs over 215 real open-access documents**, retrieved from
  DOAJ — the source §10.7.1 verified by live call. Every document records its DOI or journal
  in `source` and its terms in `licence`. Nothing here is generated: the text is what the
  journals published.
- **106 English and 105 Arabic.** §22.1 makes the two languages equal, so the split is balanced
  by construction and `GoldSet.validate` refuses a set that has drifted to one of them.
- **Arabic verified locally, not trusted upstream.** §10.7.1 records that DOAJ's article-level
  language filter is the *journal's* declared language rather than the article's, and that the
  first sampled article from an Arabic-designated journal was written in Indonesian. Every
  Arabic document here was kept only after its own abstract passed a script check — the same
  mitigation §10.7.1 makes mandatory in the product, applied to the evaluation corpus that
  measures it.
- **That check separates script, not language, and `ar-065` is the limit it reached.** Persian
  and Arabic share the script, so a genuine Persian abstract passes a script check, and `ar-065`
  did. Catching it needed a reader, not a rule: it is why a new pair is added by curation and
  why this note exists rather than a detector.
- **A handful of documents carry `licence_cleared: false`** and are referenced by no pair.
  They are indexed and must never be returned (§10.3.1), which is the licence gate exercised
  against the real query rather than against a double.

## What this set is not yet, stated plainly

Four gaps, each recorded here rather than left for a reader to discover:

1. **The queries are the papers' own titles, not students' questions.** Title-as-query is
   an established information-retrieval proxy and the relevance labels it produces are
   exact — but a title shares vocabulary with its own abstract, so the lexical arm finds it
   more easily than it would find the answer to "why does this happen in the first place".
   The set therefore measures *regression* well and *difficulty* weakly.
2. **§10.13 asks for pairs "drawn from real course material".** No course material exists
   yet: the book-library scanning operation is an external dependency (plan §0.5), and
   §10.1.1 makes its absence ordinary rather than blocking. Open-access academic prose is
   the closest real substitute, and it is real — but it is a substitute.
3. **The university and major on each document are the harness's own labelling**, not a
   claim about the paper. They exist so silo-fallback correctness is measurable at all
   (§10.5); the `source` and `licence` fields carry the document's actual provenance.
4. **Four Arabic pairs lead with English.** `ar-040`'s title is English alone, and those of
   `ar-032`, `ar-063` and `ar-070` give the English title before the Arabic one. The 2026-12-12
   answers to all four are in English, so a mean over the Arabic answers includes them.

**The honest way to close all four is the same one:** as the book library lands, pairs
drawn from it — with real student questions against real course material — replace and
outnumber these. The thresholds in `manifest.json` are measured against *this* set and move
with it, which is why they live beside the pairs rather than in code.

## Adding a pair

Append one line to `pairs.jsonl`:

```json
{"id": "en-207", "query": "...", "language": "en", "relevant_chunk_ids": ["en-doc-041-c0"], "supporting_quote": "a verbatim span of that chunk", "expected_silo": "university_major", "university": "University of Jordan", "major": "Biology"}
```

`GoldSet.validate` refuses a pair whose chunks do not exist, whose supporting quote is not
in one of them, whose silo expectation it does not recognise, or whose `language` is not one
the harness scores — each of which would otherwise make a *number* wrong rather than merely
the data untidy. It cannot see that a pair labelled `ar` is written in another language that
shares the script; that one is the curator's, and `ar-065` is the pair that proves it.
