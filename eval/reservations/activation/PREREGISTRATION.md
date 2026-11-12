# Reranker activation: the rule, written before any result

Founder brief of 2026-11-10: implement, integrate and activate the reranker and page embedder.
Both were selected by desk evaluation on 2026-11-07. This records what would have counted against
activating each, before either was measured.

## Reranker (`cohere/rerank-5-fast`)

**Comparison.** The book library's pipeline over `eval/gold/v2`, with and without the rerank stage,
through the production client, nDCG@10 per pair (`tools/retrieval_activation.py`).

**Rule, in order.**

1. Non-inferior in each language: the 95% paired bootstrap interval's lower end is above -0.01.
2. No loss pooled: the mean difference is at least zero.
3. Timing (`tools.reservation_probe rerank`): 40 documents answer inside the 5-second ceiling at the
   90th percentile, in both languages.
4. Billing: what the gateway bills never exceeds the estimate by more than `INPUT_TOLERANCE`.

Any failure leaves the stage off and goes to the founder with the evidence.

## Page embedder (`cohere/embed-5-fast`)

**Comparison.** The confirmatory corpus of `eval/pixel/confirmatory-v1`, re-run on this model
(`tools/pixel_retrieval.py`), `visual+text` against `text`, by the decision rule already fixed in
that directory's `PREREGISTRATION.md`.

**Transport.** `tools/stop_visual.py` proves a page image is read as pixels.

## What each failure would mean

A reranker that fails rule 1 or 2 is worse than none on this data. A page embedder that fails its
rule, or a corpus that cannot be rebuilt, leaves the book library on its measured hybrid ranking
rather than a ranking nobody has measured, and is reported as such.

## Outcome

Recorded in `README.md` beside this file, including the rule English did not meet.
