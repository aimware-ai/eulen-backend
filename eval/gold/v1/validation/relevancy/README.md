# Arabic `answer_relevancy` calibration — the measurements

Why `eulen/knowledge/evaluation/relevancy.py` exists, in the numbers it was built from.
Every file here is a measurement, not a summary; the published agreement in
`../../judge_agreement.json` can be recomputed from them.

The rater's side is `../evaluator_scores.json` — collected blind, before any of this work,
and **never re-elicited**. Only the judge's side moved across these iterations, which is
what makes them comparable to each other.

## What was wrong

`ragas` scores relevancy by generating questions from the answer and taking the mean cosine
against the user's question. The construct is sound. The inputs it was giving itself were
not, and all four causes were measured before anything was changed:

| Cause | Effect |
|---|---|
| Generic generated questions — "what is the objective of the mentioned study?" | cosine collapsed to ~0.45; the largest single cause |
| English drift on Arabic answers | ~0.05 of cosine |
| Source framing, and a stray `[1]` citation marker, inside the generated question | dilutes the subject with boilerplate the user's question never had |
| `user_input` compared as a bare title against an interrogative | **0.0824**, on every sample measured |

The baseline's signature was not noise: of 40 judgments, **21 disagreed and every one ran
the same way** — the judge scoring into a lower band than the rater, none higher.

## The files

| File | What it holds |
|---|---|
| `iterations.json` | Per-iteration agreement, rank correlation, band distribution and every per-sample score |
| `title_vs_question_ceiling.json` | The same generated questions scored against the bare title and against the title rephrased as a question |
| `embeddings_rejected.json` | The embedding comparison, including the variant that scored highest and was rejected |
| `heldout.json` | The confirmation on samples the development sample did not contain |
| `population_212.json` | `answer_relevancy` over all 212 answers, the basis for the re-derived `tier2_answer_relevancy` floor |

## The result

| Iteration | Agreement | Spearman |
|---|---|---|
| stock `ragas` | 0.475 | 0.680 |
| + same language, specific subject | 0.700 | 0.579 |
| + asked directly, no source framing | 0.725 | 0.701 |
| + user input normalised to question form | **0.750** | **0.724** |

Agreement rose **and** rank correlation ended higher than it started. That pairing is the
point: a change that had merely shifted the scale would have bought agreement while leaving
the ordering alone, which is exactly what the rejected variant did.

## What was rejected, and why it matters more than what was adopted

Swapping the judge's embedding to `intfloat/multilingual-e5-large` scored **0.850** — better
than anything adopted. It was rejected because, over identical generated questions:

- rank correlation was unchanged (0.713, against `bge-m3`'s 0.724), and
- its band distribution collapsed to `{low: 5, high: 35}` — **nothing in the middle band**.

It had not learned to judge. It had shifted the scale until more samples landed in whichever
band the rater used most, and lost the ability to say "partly relevant" doing it. Reporting
rank correlation and band usage beside agreement is what made that visible.

## Held-out confirmation

Three iterations were measured against one set of forty samples, which is how a principled
change quietly stops generalising. The final configuration was therefore re-measured on
**forty grounded Arabic samples the development sample did not contain**, scored through
`tools.judge_validation`'s own `build_judge` rather than the diagnostic harness, against a
fresh blind rater.

| Set | Agreement | Judge lower / higher |
|---|---|---|
| Development (40) | 0.750 | 7 / 3 |
| **Held-out (40, disjoint)** | **0.725** | **4 / 7** |
| Production path (40, development set) | 0.800 | — |

The floor is 0.70. The held-out figure is the one to trust, and the residual bias has
changed sign — a metric that had simply been pushed upwards would still be
one-directional.

## Reproducing it

`uv run python -m tools.judge_validation emit` then `agree` re-measures the adopted
configuration against the committed rater scores and rewrites
`../../judge_agreement.json`. The rejected variants are not reachable from the shipped
tools by design — their per-sample scores are preserved here instead, which is what a
reader needs to check the claim without re-running anything.

## What this cost the release gate

Raising the metric's scale made the committed floor stale — `tier2_answer_relevancy: 0.42`
was calibrated against the uncalibrated metric and would no longer have caught a regression
back to it. Re-derived over all 212 answers by the rule `manifest.json` already states, 0.10
beneath the worse language:

| Language | Before | After |
|---|---|---|
| Arabic | 0.5376 | **0.6632** |
| English | 0.5220 | 0.5624 |

Floor **0.42 → 0.46**. Note which language moved: the repaired generation step fixed
Arabic-specific failures, so Arabic gained 0.126 against English's 0.040, and **English is
now the worse language on this metric**. It would repay the same treatment; nothing here
was tuned for it.
