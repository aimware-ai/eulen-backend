# The retrieval gold set (§10.13, §32.45)

This directory holds the versioned evaluation set §10.13 requires. `v1` is the current
version; a change that alters what a metric *means* becomes `v2` beside it rather than an
edit that makes yesterday's score incomparable with today's. Adding pairs to an existing
version is expected — that is what "grown when a production failure reveals a gap the set
did not cover" means.

Run it with:

```
uv run python -m tools.retrieval_eval --tier 1     # every merge, zero inference
uv run python -m tools.retrieval_eval --tier 2     # nightly and per release candidate
```

## Files

| File | What it holds |
|---|---|
| `manifest.json` | The version, what the set is, and the thresholds **Tier 1 and Tier 2** gate on |
| `corpus.jsonl` | One document per line, with its chunks, its real source and its licence |
| `pairs.jsonl` | One labelled query per line: the query, its relevant chunks, and a verbatim supporting quote |
| `judge_agreement.json` | Written by the Arabic judge validation (§32.45). Tier 2 refuses to score Arabic while it is absent, or while the recorded rate is below 0.70 |
| `answers.jsonl` | Answers produced by a real generation pass, for Tier 2 to judge. Written by `tools.gold_answers`. **Committed**, because the published agreement rate cannot be recomputed without the samples it was measured over |
| `validation/` | The Arabic judge validation's raw evidence — both raters' per-judgment scores, the sheet they scored, the brief they scored against, the agreement arithmetic, and how the answers were generated |

## What v1 is

- **216 real open-access documents**, retrieved from DOAJ — the source §10.7.1 verified by
  live call. Every document records its DOI or journal in `source` and its terms in
  `licence`. Nothing here is generated: the text is what the journals published.
- **212 pairs, 106 English and 106 Arabic.** §22.1 makes the two languages equal, so the
  split is even by construction and `GoldSet.validate` refuses a set that has drifted to
  one of them.
- **Arabic verified locally, not trusted upstream.** §10.7.1 records that DOAJ's
  article-level language filter is the *journal's* declared language rather than the
  article's, and that the first sampled article from an Arabic-designated journal was
  written in Indonesian. Every Arabic document here was kept only after its own abstract
  passed a script check — the same mitigation §10.7.1 makes mandatory in the product,
  applied to the evaluation corpus that measures it.
- **A handful of documents carry `licence_cleared: false`** and are referenced by no pair.
  They are indexed and must never be returned (§10.3.1), which is the licence gate
  exercised against the real query rather than against a double.

## What v1 is not yet, stated plainly

Three gaps, each recorded here rather than left for a reader to discover:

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

**The honest way to close all three is the same one:** as the book library lands, pairs
drawn from it — with real student questions against real course material — replace and
outnumber these. The thresholds in `manifest.json` are measured against *this* set and move
with it, which is why they live beside the pairs rather than in code.

## Adding a pair

Append one line to `pairs.jsonl`:

```json
{"id": "en-207", "query": "...", "language": "en", "relevant_chunk_ids": ["en-doc-041-c0"], "supporting_quote": "a verbatim span of that chunk", "expected_silo": "university_major", "university": "University of Jordan", "major": "Biology"}
```

`GoldSet.validate` refuses a pair whose chunks do not exist, whose supporting quote is not
in one of them, or whose silo expectation it does not recognise — each of which would
otherwise make a *number* wrong rather than merely the data untidy.
