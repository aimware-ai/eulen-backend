# Fitted coverage grades — result

Run on 2026-10-24 under `fitted-grades-preregistration.md` (SHA-256 `fd7bbbcfb7985337ccefac39a0c5d48d1f7e2990e6a92a22105efdfeca5c924a`), pushed at `06bfc68`
before any grade existed. The fitted values were pushed at `5e3fd86`, with the development grades
and the fresh rater's scores, before the held-out and fresh sets were graded. Every run graded every
sample, with no failures.

## Fitted values

complete 1.0, **mostly 0.8, partial 0.65, slight 0.5**, none 0.0.
These were fitted once, on the development set, to the mean of its three raters (`fit.json`).

## Outcome: every criterion holds

| | Criterion | Runs 1, 2, 3 | |
|---|---|---|---|
| C1 | Development vs `../evaluator_scores.json`, ≥ 0.70 each | 0.725, 0.750, 0.750 | holds (in-sample) |
| C2 | Held-out vs its rater, ≥ 0.70 each | 0.825, 0.800, 0.825 | holds |
| C3 | Fresh vs its rater, ≥ 0.70 each (17 of 24) | 0.792, 0.833, 0.833 | holds |
| C4 | Held-out mean Spearman ≥ 0.272 | 0.895, 0.883, 0.889 (mean 0.889) | holds |
| C5 | Held-out middle band ≥ 4 each | 18, 19, 18 | holds |
| C6 | Held-out + fresh, ≤ 80% of disagreements one way | 6 lower / 6 higher (50%); 6 lower / 6 higher (50%); 6 lower / 5 higher (55%) | holds |

For comparison, the current metric on the held-out set scored 0.675, 0.65 and 0.70, with Spearman
about 0.27.

- **Fresh set.** Spearman 0.861, 0.865, 0.865; bands 0/12/12, 0/11/13, 0/11/13 (low/middle/high).
- **Direction differs by set.** The judge sits above the held-out rater (mean
  0.740 against 0.635) and a little below the fresh one (0.793 against 0.725). Where it disagrees, it errs both ways, not one.

## What follows, as pre-registered

The fitted grade is adopted for `answer_relevancy` in both languages. The steps:
1. An official judge pass on the development set.
2. Re-running Tier 2.
3. Re-deriving `tier2_answer_relevancy`'s floor by the existing rule.

Before merging, the founder decides the judge embedding model, which this metric no longer uses.
