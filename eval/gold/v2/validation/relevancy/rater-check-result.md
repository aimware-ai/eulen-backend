# Rater check — result

Run on 2026-10-23 under `rater-check-preregistration.md` (SHA-256 `ebceb3275a429a18adcf5a862cc19d19cff9109d68150b96658ceb5b1cb6e43b`, commit `335f9c9`),
which was committed before the rater scored anything. A fresh blind AI evaluator scored
`answer_relevancy` alone on the 40 development samples (`coverage_runs/devcheck_rater_scores.json`).
Every tool call in its session transcript stayed inside its own directory. No judge ran.

## Outcome: no context effect

| | Agreement |
|---|---|
| **R1**, design 2 against this rater, three runs | 0.600, 0.700, 0.625 (Spearman 0.854, 0.868, 0.869) |
| **R2**, this rater against the development evaluators | 0.875 (first), 0.875 (second); they agree with each other at 0.900 |
| **R3**, the current metric against this rater, two judge passes | 0.550, 0.525 |

R2 is at least 0.70 against both development evaluators, and R1 is below 0.70 in two of three runs.
That is the pre-registered "no context effect" outcome. Three independent raters read these 40
samples alike whether they score one metric or four. The development evaluators' scale for partial
answers belongs to the samples and the readers, not to the sheet, and design 2 is harsher than all
three on them. It matches the held-out rater (0.80 in all three runs) on different samples.

## What this leaves

- **Neither design is adopted** (`coverage-preregistration.md`); the current metric stays. Against
  the development raters it agrees at 0.525–0.60, with Spearman about 0.45.
- **The cause of the low agreement is established.**
  - The current metric scores topical alignment, not whether the answer answers, so it orders
    answers badly: Spearman 0.26–0.29 on the held-out set.
  - A completeness grade on the brief's anchors orders them well (0.85–0.90) but sets partial
    answers lower than these raters do (~0.25–0.5 against 0.55–0.80).
- **Which scale is right is a judgement about the reference, not something more runs can settle.**
  Per the pre-registration it is the founder's.
