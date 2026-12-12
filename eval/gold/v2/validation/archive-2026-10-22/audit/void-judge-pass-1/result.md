# Judge pass 1 — void under V1

Run on 2026-10-22 under `../preregistration.md` (SHA-256 `f01a76193c3015487924ad5f2955fa53b0ac9a2ad3d83523a3dee365da498f37`, commit `753960f`), which was
committed before the judge or any evaluator scored this sample.

## Outcome

**V1 fired, so this measurement is void.** `judge_scores.json` in this directory holds 159 of the 160
judgments: `ar-043` `faithfulness` is missing. The provider answered that call with HTTP 429
`engine_overloaded` ("Model busy, retry later") once in 611 calls. The client's retries ran out, and
`tools.judge_validation emit` logged "A Tier-2 metric could not be scored; the run continues". V1
voids a measurement whose score files do not cover the same pair ids and four metrics with no missing
judgment, and it is applied as written.

The judge-versus-evaluator agreement was **not computed** before the decision below, so the choice
could not depend on it.

## What was established before the void

These involve no judge score.

- **V1, everything except the judge's coverage, was clean:**
  - the sheet `emit` wrote is byte-identical to the one the three raters scored;
  - each rater's file holds every judgment exactly once, in [0, 1], with a reason;
  - every tool call in each rater's session transcript stayed inside its own directory;
  - no rater's brief or sheet was modified.
- **V2:** the second evaluator agrees with the first on 152 of 160 judgments, **0.95**.
- **V3:** the repeat agrees with the first evaluator on 38 of 40 judgments for the ten samples, **0.95**.

## Decision

The founder decided on 2026-10-22 to run the judge pass again under a new pre-registration
(`../preregistration-rerun.md`). The three raters' blind scores are reused, since none of them saw a
judge score.
