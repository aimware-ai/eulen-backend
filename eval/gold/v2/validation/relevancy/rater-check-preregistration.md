# Rater check — pre-registration

Written 2026-10-23, before the rater described here has scored anything. Founder decision
2026-10-23: test whether the development evaluators' scale for partial answers comes from scoring
all four metrics at once.

## Why

The coverage-weighted metric failed its pre-registration (`coverage-preregistration.md` and its
addendum), so the current metric stays. Its second design agreed with the held-out rater at 0.80
in all three runs (Spearman 0.89, against 0.27 for the current metric). On the development set it
agreed at 0.60–0.65 with both development evaluators (`../evaluator_scores.json`,
`../audit/evaluator_2_scores.json`), and it was lower in every disagreement.

In 15 consistent disagreements the evaluators gave answers they themselves describe as "only
partly answers" scores of 0.55–0.80, against the brief's "~0.5 = partially answers it". The
development evaluators scored relevancy on a four-metric sheet. The held-out rater scored a
relevancy-only one. Which of the two produces their scale is not known.

## The check

- **A fresh blind AI evaluator** scores `answer_relevancy` only:
  - on the same 40 development samples (`../evaluator_sheet.json`, `metrics` reduced to
    `answer_relevancy`);
  - from the same brief;
  - in an isolated directory, without seeing any judge or evaluator score.
- **No judge runs.** Its scores are compared, by `tools.judge_validation.compare`'s three-band rule,
  with:
  - **R1:** the stored design-2 values (`coverage_runs/design2_dev.json`, three runs);
  - **R2:** both development evaluators;
  - **R3:** the current metric's two judge passes on these samples (`../judge_scores.json` and
    `../audit/void-judge-pass-1/judge_scores.json`).

## What the outcomes mean

Nothing is adopted on any outcome. Each comes back to the founder.

- **Context effect:** R1 ≥ 0.70 in all three runs, and R2 < 0.70 against both development
  evaluators. The relevancy-only rater reads partial answers as the brief and design 2 do, and the
  four-metric reference does not. Whether the official reference should change is the founder's
  decision.
- **No context effect:** R2 ≥ 0.70 against both development evaluators, and R1 < 0.70 in any run.
  The leniency belongs to these samples or to the evaluators, not to the sheet. Design 2 is
  harsher than the brief's readers on them.
- **Anything else** is reported as measured, with no reading imposed on it.
