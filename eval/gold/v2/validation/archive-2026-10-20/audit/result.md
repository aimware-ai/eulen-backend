# Evaluator audit — result

Run 2026-10-21 under `preregistration.md` (SHA-256
`e2dde580db4e2fc0f8eefba745555584ae0fc456396bb67b8b175bfc09d91937`, written before any result below
existed). No judge call was made. Every evaluator and the reviewer worked in a directory holding only
the brief, the sheet and (for the reviewer) the 80 relevancy and faithfulness judgments.

## Outcome

**No void criterion fired, so 0.6813 stands and the gate applies.** The rate is under the 0.70 minimum,
so no `judge_agreement.json` is written for v2 and Arabic Tier 2 stays refused. As decided, that means
nothing is certified for the Arabic judge on this generation; it is not a finding that the judge failed.
The archived 0.8688 (`../../archive-2026-09-09/`) is not substituted for it.

## The four criteria

| Criterion | Result | Fires |
| --- | --- | --- |
| V1 integrity | The sheet, judge scores and both evaluators' scores cover the same 40 pair ids and four metrics; 160 judgments each, none duplicated or missing, all in [0, 1]; the judge's sample list equals the sheet's; the sheet's keys are `metrics`, `samples`, `pair_id`, `question`, `answer`, `retrieved_contexts`, `reference` (no score). The second evaluator and the repeat state they read only their own directory; the first evaluator's notes do not say which directories it read. | No |
| V2 evaluator vs evaluator | `evaluator_2_scores.json` vs `../evaluator_scores.json`: 150 of 160 in the same band, **0.9375**. By metric: relevancy 0.875, precision 0.925, recall 0.975, faithfulness 0.975. | No (needs < 0.70) |
| V3 self-consistency | `evaluator_1_repeat_scores.json` vs the first evaluator, samples at positions 0, 4, ..., 36 (ar-000, 010, 020, 030, 043, 053, 066, 075, 087, 097): 38 of 40, **0.95**. By metric: relevancy 0.9, precision 1.0, recall 0.9, faithfulness 1.0. | No (needs < 0.70) |
| V4 rubric misreading | `rubric_review.json`: of the 39 relevancy and faithfulness judgments on which the judge and the first evaluator differ in band, **0** were labelled evaluator-departs-from-brief, 16 judge-departs-from-brief, 23 defensible-either-way. | No (needs ≥ 5 on one rule) |

## Reported, not decisive

- The judge's agreement with the second evaluator is **0.6625** (relevancy 0.375, precision 0.775,
  recall 0.9, faithfulness 0.6), against 0.6813 with the first. The shortfall does not depend on which
  of the two evaluators scored.
- The reviewer's 16 judge-departs labels (5 relevancy, 11 faithfulness) are findings about the judge,
  not defects of the measurement, and are reported as the pre-registration says. In faithfulness the
  judge gave low values (0.2 to 0.58) to answers whose factual claims the reviewer found traceable to
  the passages (ar-000, 004, 017, 028, 043, 051, 056, 066, 070, 077, 100). In relevancy it gave 0.0 to
  answers that address the question's general proposition and decline only a detail (ar-035, 091), near
  1.0 to answers that say they cannot address the core (ar-043, 056), and 0.63 to an answer that squarely
  covers what was asked (ar-105).
- The result is three judgments under the minimum (109 of 160; 112 meets it). The pre-registration
  names that nearness as no ground for voiding.

## What this does not establish

- All three evaluators and the reviewer are AI models of one family, not humans. Agreement between them
  (V2, V3) shows the scoring is reproducible, not that it is correct; §32.45's "human-scored" wording is
  still unmet.
- The reviewer saw both sides' values for the judgments it labelled, as the pre-registration required.
- Context precision and recall are 0.0 for most samples on both sides, because the retrieved passages
  rarely contain the reference (`../generation.json`; 3 of 95 Arabic turns). Their agreement (0.825,
  0.875) rests largely on both sides agreeing about a constant, which `degenerate` in `../agreement.json`
  does not flag (concentration 0.75 to 0.875, ceiling 0.9).
