# Evaluator audit — pre-registration

Written 2026-10-21, before any audit result exists. It applies to the measurement on the
2026-10-21 answers the audit the founder decided on 2026-10-21 for the measurement on the
2026-10-20 answers (`../archive-2026-10-20/audit/preregistration.md`). Its voiding criteria are
copied from that protocol unchanged, so nothing here was chosen after seeing this result.

## Why there is an audit

`eval/gold/v2/answers.jsonl` was regenerated on 2026-10-21 (`../generation.json`), and the Arabic
judge validation (§32.45) was re-run on it. The judge was scored over a fresh 40-sample draw, and a
blind AI evaluator (`../evaluator_scores.json`, "Claude Opus (blind AI evaluator, fresh context; not
a human)", scored 2026-10-21) scored the same sheet without seeing any judge score.
`../agreement.json` finds 119 of 160 judgments in the same band, 0.7438, against a minimum of 0.70.

| Metric | Agreement |
| --- | --- |
| `answer_relevancy` | 0.525 |
| `context_precision` | 0.90 (flagged `degenerate`) |
| `context_recall` | 0.95 |
| `faithfulness` | 0.60 |

112 matches would meet the minimum, so the result is seven judgments above it.

The founder's decision on the previous measurement was that a measurement is audited before it is
believed. A rate that meets the minimum is the one that opens Arabic Tier 2, so it needs the audit
at least as much as a rate that does not.

## What follows from the outcome

- **If no criterion fires,** 0.7438 stands and `../../judge_agreement.json` is committed exactly as
  `tools.judge_validation agree` wrote it. Arabic Tier 2 is then no longer refused for this
  generation, but no Arabic Tier 2 run is made without the founder approving its spend.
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
  are ar-000, ar-010, ar-020, ar-032, ar-045, ar-055, ar-067, ar-077, ar-088 and ar-098. The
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
- The rate with `context_precision` left out. That metric is flagged `degenerate` in
  `../agreement.json`: the evaluator gave its most common value to 0.925 of its judgments, against a
  ceiling of 0.9. Computed from `../agreement.json` before this audit, the rate without it is 83 of
  120, **0.6917**.

  The gate's rule counts every metric, and `tools/judge_validation.py` thresholds no diagnostic
  ("reported alongside, and never thresholded"). So this figure does not change the outcome. It is
  reported because part of the headline rests on a metric that both raters scored almost
  constantly.

## Procedure that fixes the rest

- Evaluators work only from `evaluator_brief.md` and `evaluator_sheet.json`, in a directory that
  holds nothing else, a few samples at a time. They are told the brief's output format, and they keep
  any working file inside their own directory.
- The agreement statistic is `tools.judge_validation.compare`'s three-band rule, with bands cut at
  1/3 and 2/3 of [0, 1].
- The outcome is recorded in `result.md` in this directory, together with the SHA-256 of this file.
- The audit spends no judge call.
