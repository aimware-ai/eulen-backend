# Evaluator audit — pre-registration

Written 2026-10-21, before any audit result exists, under the founder's decision of the same day.

## Why there is an audit

The Arabic judge validation (§32.45) was re-run on the regenerated answers
(`../generation.json`). The judge was scored over a fresh 40-sample draw and a blind AI evaluator
(`../evaluator_scores.json`, "Claude Opus (blind AI evaluator, fresh context; not a human)", scored
2026-10-21) scored the same sheet without seeing any judge score. `../agreement.json` computes
109 of 160 judgments in the same band, 0.6813, against a minimum of 0.70. The shortfall sits in
`answer_relevancy` (0.45) and `faithfulness` (0.575); `context_precision` (0.825) and
`context_recall` (0.875) are above it. 112 matches would have met the minimum, so the result is
three judgments short of it.

## Decision (founder, 2026-10-21)

- Neither 0.6813 nor the archived 0.8688 is published as the Arabic agreement. The new measurement
  is recorded here as **unvalidated pending this audit**.
- No `eval/gold/v2/judge_agreement.json` is written, so Arabic Tier 2 stays refused. That refusal
  means nothing is certified; it is not a finding that the judge failed.
- The archived 0.8688 record is not substituted for it.
- The audit spends no judge calls. It has three parts: a second blind evaluator on the same sheet,
  the first evaluator's scoring repeated on a subset for self-consistency, and a review of the
  `answer_relevancy` and `faithfulness` judgments for misreadings of the rubric.
- If the audit finds a defect in the measurement process, the measurement is void and a new,
  pre-registered one is run. If it finds none, 0.6813 stands and the gate applies.

## What would void the measurement

The measurement is void if **any** of the following is found. They are fixed here, before the audit
runs, and are applied as written.

- **V1 — integrity.** The sheet, the judge scores and the evaluator scores do not cover the same 40
  pair ids and four metrics with no duplicate or missing judgment and every value inside [0, 1]; or
  the sheet carried a judge score; or the evaluator's own notes show it read anything outside its
  isolated directory.
- **V2 — the evaluator side is not reproducible between evaluators.** A second blind evaluator
  (fresh context, the same brief and the same sheet, no sight of the first evaluator's scores or the
  judge's) agrees with the first evaluator on fewer than 0.70 of the 160 judgments, by the same
  three-band rule `tools/judge_validation.py` uses between judge and evaluator.
- **V3 — the evaluator is not consistent with itself.** The first evaluator's procedure repeated by
  a fresh instance (same model, brief and slice-by-slice procedure, no sight of the first scores) on
  the ten samples at sheet positions 0, 4, 8, ..., 36 (zero-based; 40 judgments) agrees with the
  first evaluator's scores on those samples on fewer than 0.70 of those judgments.
- **V4 — the rubric was misread.** A reviewer (fresh context; given the brief, the sheet, the first
  evaluator's scores and reasons, and both sides' values for every `answer_relevancy` and
  `faithfulness` judgment) labels each judgment on which the two sides fall in different bands as
  one of: `evaluator-departs-from-brief`, `judge-departs-from-brief`, or `defensible-either-way`. An
  `evaluator-departs-from-brief` label must quote the sentence of `evaluator_brief.md` it contradicts
  and state the rule the evaluator applied. The measurement is void if **five or more** judgments
  carry the same stated rule.

Not a ground for voiding: a difference between what the brief asks and what the judge's metric
implements (for example how an embedding-based relevancy score treats a declined answer), random
scoring error, or the result's nearness to 0.70. A construct difference is a finding about the judge
and is reported as one.

## Reported, not decisive

The judge's agreement with the second evaluator, per metric and overall, is reported. It does not
change the outcome unless one of V1–V4 fires.

## Procedure that fixes the rest

- Evaluators work only from `evaluator_brief.md` and `evaluator_sheet.json`, in a directory that holds
  nothing else, four samples at a time, and are told the output format of the brief.
- The agreement statistic is `tools.judge_validation.compare`'s three-band rule: bands cut at 1/3 and
  2/3 of [0, 1].
- The outcome is recorded in `result.md` in this directory with the SHA-256 of this file.
