# Evaluator audit — result

Archived on 2026-10-22, when `eval/gold/v2/answers.jsonl` was regenerated, with the rest of the
2026-10-21 measurement (`../`). `preregistration.md` is kept byte for byte so that the SHA-256 below
still holds, so its paths are relative to where it was written, `eval/gold/v2/validation/audit/`.

Run on 2026-10-21 under `preregistration.md` (SHA-256
`fdf76ec8f03e35db9a77d78975749bd199d5e5bbb0008a1bf044952040e4fc6d`), which was committed before any
result below existed (commit `18d19c3`). No judge call was made. Each evaluator and the reviewer
worked in a directory that held only:
- the brief and the sheet; or
- for the reviewer, the brief, the sheet, the first evaluator's scores and the 80 relevancy and
  faithfulness judgments.

## Outcome

**No void criterion fired, so 0.7438 stands and the gate applies.** The rate meets the 0.70
minimum, so `../judge_agreement.json` is committed as `tools.judge_validation agree` wrote it,
and Arabic Tier 2 is no longer refused for this generation. As pre-registered, no Arabic Tier 2 run
is made without the founder approving its spend.

## The four criteria

| Criterion | Result | Fires |
| --- | --- | --- |
| V1 integrity | Clean. See below. | No |
| V2 evaluator vs evaluator | `evaluator_2_scores.json` vs `../evaluator_scores.json`: 146 of 160 in the same band, **0.9125**. By metric: relevancy 0.825, precision 0.95, recall 0.925, faithfulness 0.95. | No (fires below 0.70) |
| V3 self-consistency | `evaluator_1_repeat_scores.json` vs the first evaluator, on the samples at positions 0, 4, ..., 36 (ar-000, 010, 020, 032, 045, 055, 067, 077, 088, 098): 35 of 40, **0.875**. By metric: relevancy 0.70, precision 1.0, recall 1.0, faithfulness 0.80. | No (fires below 0.70) |
| V4 rubric misreading | `rubric_review.json`: the judge and the first evaluator differ in band on 35 relevancy and faithfulness judgments. The reviewer labelled **0** of them evaluator-departs-from-brief, 12 judge-departs-from-brief and 23 defensible-either-way. Every departure label quotes a sentence that occurs verbatim in the brief. | No (fires at 5 or more on one rule) |

V1 was checked on these points:
- The sheet, the judge scores and all three evaluators' scores cover the same pair ids and the four
  metrics. The first and second evaluators have 160 judgments each and the repeat has 40, with none
  duplicated or missing and all in [0, 1].
- The judge's sample list equals the sheet's, in order.
- The sheet's keys are `metrics`, `samples`, `pair_id`, `question`, `answer`, `retrieved_contexts`
  and `reference`, so it carries no score.
- No rater relied on its own account alone. Every tool call each rater made was read from its
  session transcript, and none named a path outside its own directory.
- The first evaluator wrote working files beside its directory rather than inside it. It read back
  only those files and the two inputs. They were moved into its directory afterwards.

## Reported, not decisive

- **The judge against the second evaluator: 0.7188** (115 of 160). By metric: relevancy 0.425,
  precision 0.925, recall 0.925, faithfulness 0.60. The rate clears the minimum with either
  evaluator.
- **The rate without `context_precision` is 0.6917** (83 of 120). That metric is flagged
  `degenerate` in `../agreement.json`, because the evaluator gave 0.925 of its judgments one value.
  The gate counts every metric, so this does not change the outcome. Part of the headline rests on
  a metric both raters scored almost constantly near 1.0. That is the mirror image of the 2026-10-20
  measurement, whose context metrics sat near 0.0.
- **Two metrics are under 0.70 between judge and evaluator:** `answer_relevancy` 0.525 (Spearman
  0.09) and `faithfulness` 0.60. `../judge_agreement.json` publishes both as
  `below_floor_metrics` beside the headline. An Arabic Tier 2 number for either metric is weaker
  evidence than the headline suggests.
- **Twelve judge-departs labels.** These are findings about the judge, not defects of the
  measurement, and are reported as the pre-registration says.
  - Relevancy, 9 labels:
    - it scored partial answers near-complete: ar-020, 034, 045, 047 and 062, all 0.86 to 0.98;
    - it did not penalise incompleteness or padding: ar-012 and 026;
    - it gave 0.0 to an answer that does address the question: ar-007;
    - it gave 0.57 to a complete answer: ar-022.
  - Faithfulness, 3 labels:
    - it scored claims that trace to the passages as unsupported: ar-083 at 0.41 and ar-085 at 0.14;
    - it credited general knowledge the answer itself flags: ar-093 at 0.79.
- **Every rater counted source-type labels as unsupported claims.** These are the answer's own
  "course material", "preprint" and "peer-reviewed". The model was shown such a label above every
  passage (`eulen/knowledge/passages.py`, `render`). `tools/gold_answers.py` records only the passage
  text, so neither the judge nor the evaluators could see the labels. This lowers measured
  faithfulness on answers that obey §22.4's disclosure rule. It is a finding about the measurement's
  inputs, not about agreement, and is put to the founder separately.

## What this does not establish

- Every evaluator and the reviewer is an AI model of one family, not a human. Agreement between them
  (V2, V3) shows the scoring is reproducible, not that it is correct. §32.45's "human-scored" wording
  is still unmet.
- The reviewer saw both sides' values for the judgments it labelled, as the pre-registration
  required.
- The rate holds for the answers it was measured on: `answers.jsonl` at SHA-256
  `d27fb3c09f5e445db708aa1ba76556f7907a1d0cf6bf38cc7ea276e3c1436986`. A regeneration starts the
  validation over.
