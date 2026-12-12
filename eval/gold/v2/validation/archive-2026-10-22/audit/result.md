# Evaluator audit — result

Run on 2026-10-22 under `preregistration.md` (SHA-256 `f01a76193c3015487924ad5f2955fa53b0ac9a2ad3d83523a3dee365da498f37`, commit `753960f`) and
`preregistration-rerun.md` (SHA-256 `3a3bb3fb6287aff73f85c18de6b56104d1f57595ec55a8c44bc343c99354d54d`, commit `f51c6cf`). Each was committed before
the result it governs existed. Judge pass 1 was void under V1 (`void-judge-pass-1/result.md`). This is
judge pass 2, with the three raters' blind scores reused.

Each evaluator and the reviewer worked in a directory that held only:
- the brief and the sheet (the repeat's sheet held only its ten samples); or
- for the reviewer, the brief, the sheet, the first evaluator's scores, and the judge's and the
  first evaluator's values for the 80 relevancy and faithfulness judgments.

## Outcome

**No void criterion fired, so 0.8125 stands and the gate applies.** The judge and the first evaluator
place 130 of 160 judgments in the same band, at or above the 0.70 minimum.
`../../judge_agreement.json` is committed as `tools.judge_validation agree` wrote it, and Arabic
Tier 2 is no longer refused for this generation.

| Metric | Agreement | 2026-10-21 answers |
| --- | --- | --- |
| `answer_relevancy` | 0.60 | 0.525 |
| `context_precision` | 0.95 | 0.90 (`degenerate`) |
| `context_recall` | 0.875 | 0.95 |
| `faithfulness` | 0.825 | 0.60 |

## The four criteria

| Criterion | Result | Fires |
| --- | --- | --- |
| V1 integrity | Clean. See below. | No |
| V2 evaluator vs evaluator | `evaluator_2_scores.json` vs `../evaluator_scores.json`: 152 of 160 in the same band, **0.95**. By metric: relevancy 0.90, precision 0.95, recall 0.95, faithfulness 1.0. | No (fires below 0.70) |
| V3 self-consistency | `evaluator_1_repeat_scores.json` vs the first evaluator, on ar-000, 010, 020, 032, 043, 054, 064, 075, 087, 097: 38 of 40, **0.95**. By metric: relevancy 0.80, precision 1.0, recall 1.0, faithfulness 1.0. | No (fires below 0.70) |
| V4 rubric misreading | `rubric_review.json`: the judge and the first evaluator differ in band on 23 relevancy and faithfulness judgments. The reviewer labelled **0** of them evaluator-departs-from-brief, 6 judge-departs-from-brief and 17 defensible-either-way. Every quoted sentence occurs verbatim in the brief. | No (fires at 5 or more on one rule) |

V1 was checked on these points:
- The judge's second pass holds all 160 judgments. The first evaluator and the second hold 160 each,
  and the repeat 40. None is duplicated or missing, and all are in [0, 1].
- The sheet `emit` wrote is byte-identical to the one every rater scored, and its keys carry no score.
- No rater's brief or sheet changed while it worked.
- No rater relied on its own account alone. Every tool call each rater and the reviewer made was read
  from its session transcript, and none named a path outside its own directory.

## Reported, not decisive

- **The judge against the second evaluator:** 129 of 160, **0.8063**. By metric: relevancy 0.60,
  precision 0.925, recall 0.875, faithfulness 0.825. The rate does not depend on which evaluator scored.
- **No metric is flagged `degenerate`** in `../agreement.json`, so there is no rate to report without
  one.
- **The six judge departures** are four `answer_relevancy` judgments the judge scored 0.0, its
  "noncommittal" verdict, on answers that address the titled study (ar-026, ar-029, ar-041, ar-089),
  and two `faithfulness` judgments it scored 0.59 and 0.40 where the reviewer found the answers'
  claims in the passages (ar-075, ar-089). They are findings about the judge, not grounds to void.

## What this does not establish

- Every rater and the reviewer is an AI model of one family, not a human. Agreement between them shows
  the scoring is reproducible, not that it is correct. §32.45's "human-scored" wording is still unmet.
- `answer_relevancy` agrees at 0.60, under 0.70, so an Arabic Tier 2 relevancy figure is weaker
  evidence than the other three. `judge_agreement.json` lists it under `below_floor_metrics`.
- The contexts now carry the line the model read above each passage. That is the main reason
  `faithfulness` agreement rose from 0.60: both sides can now see a source's kind and title, so an
  answer that names them is no longer read as making an unsupported claim.
