# Evaluator audit — pre-registration

Written 2026-10-22, before the judge or any evaluator has scored this sample. It applies to the
measurement on the 2026-10-22 answers the audit the founder decided on 2026-10-21. Its voiding
criteria are copied unchanged from the protocol used on the 2026-10-21 answers
(`../archive-2026-10-21/audit/preregistration.md`), with only the ten V3 sample ids redrawn from
this sheet by the same positions, so nothing here was chosen after seeing a result.

## Why there is an audit

`eval/gold/v2/answers.jsonl` was regenerated on 2026-10-22 at `9961d6f` (`../generation.json`). Each
retrieved context now carries the line the model read above the passage, so the judge and the
evaluator score the contexts the model actually saw. A rate is only evidence for the answers it was
measured on, so the Arabic judge validation (§32.45) is run again: the judge scores the 40 samples
`tools.judge_validation` draws from these answers, and a blind AI evaluator (fresh context, not a
human) scores the same sheet without seeing any judge score.

The founder's decision on the 2026-10-20 measurement was that a measurement is audited before it is
believed. The audit is applied whatever the rate turns out to be.

## What follows from the outcome

- **If no criterion fires and the rate meets 0.70,** `../../judge_agreement.json` is committed exactly
  as `tools.judge_validation agree` wrote it, and Arabic Tier 2 is no longer refused for this
  generation.
- **If no criterion fires and the rate is under 0.70,** the rate stands, no `judge_agreement.json` is
  committed, and Arabic Tier 2 stays refused.
- **If any criterion fires,** the measurement is void and no `judge_agreement.json` is committed, so
  Arabic Tier 2 stays refused. A new, pre-registered measurement is put to the founder.

## What would void the measurement

The measurement is void if **any** of the following is found. They are fixed here, before the audit
runs, and are applied as written.

- **V1 — integrity.** The measurement fails this check if any of the following holds:
  - the sheet, the judge scores and the evaluator scores do not cover the same 40 pair ids and four
    metrics, with no duplicate or missing judgment and every value inside [0, 1];
  - the sheet carried a judge score;
  - the evaluator's own notes show it read anything outside its isolated directory.
- **V2 — the evaluator side is not reproducible between evaluators.** A second blind evaluator
  (fresh context, the same brief and the same sheet, no sight of the first evaluator's scores or the
  judge's) agrees with the first evaluator on fewer than 0.70 of the 160 judgments, by the same
  three-band rule `tools/judge_validation.py` uses between judge and evaluator.
- **V3 — the evaluator is not consistent with itself.** A fresh instance repeats the first
  evaluator's procedure (same model, brief and slice-by-slice procedure, no sight of the first
  scores) on the ten samples at sheet positions 0, 4, 8, ..., 36 (zero-based; 40 judgments). These
  are ar-000, ar-010, ar-020, ar-032, ar-043, ar-054, ar-064, ar-075, ar-087 and ar-097. The
  criterion fires if the repeat agrees with the first evaluator's scores on those samples on fewer
  than 0.70 of those judgments.
- **V4 — the rubric was misread.** A reviewer works in a fresh context. It is given the brief, the
  sheet, the first evaluator's scores and reasons, and both sides' values for every
  `answer_relevancy` and `faithfulness` judgment. It labels each judgment on which the two sides
  fall in different bands as one of:
  - `evaluator-departs-from-brief`;
  - `judge-departs-from-brief`;
  - `defensible-either-way`.

  An `evaluator-departs-from-brief` label must quote the sentence of `evaluator_brief.md` it
  contradicts and state the rule the evaluator applied. The measurement is void if **five or more**
  judgments carry the same stated rule.

None of the following is a ground for voiding:
- a difference between what the brief asks and what the judge's metric implements (for example, how
  an embedding-based relevancy score treats a declined answer);
- random scoring error;
- how near the result is to 0.70.

A construct difference is a finding about the judge and is reported as one.

## Reported, not decisive

- The judge's agreement with the second evaluator, per metric and overall.
- The rate with any metric `../agreement.json` flags `degenerate` left out. The gate's rule counts
  every metric, and `tools/judge_validation.py` thresholds no diagnostic ("reported alongside, and
  never thresholded"), so this figure does not change the outcome.

## Procedure that fixes the rest

- Evaluators work only from `evaluator_brief.md` and `evaluator_sheet.json`, in a directory that
  holds nothing else, a few samples at a time. They are told the brief's output format, and they keep
  any working file inside their own directory.
- The agreement statistic is `tools.judge_validation.compare`'s three-band rule, with bands cut at
  1/3 and 2/3 of [0, 1].
- The outcome is recorded in `result.md` in this directory, together with the SHA-256 of this file.
- The audit spends no judge call.
