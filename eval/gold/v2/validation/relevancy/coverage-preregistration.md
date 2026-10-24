# Coverage-weighted `answer_relevancy` — pre-registration

Written 2026-10-23, before any judge run of the change described here. The founder approved the
work and its budget on 2026-10-23, and decided that the `tier2_answer_relevancy` floor is
re-derived by `manifest.json`'s existing rule if the metric is adopted.

## The problem, from evidence already committed

On the 2026-10-22 answers the Arabic judge agrees with the blind evaluator on `answer_relevancy` at
0.60. The other three metrics agree at 0.825 to 0.95 (`../agreement.json`). The gap is not noise:

- the two judge passes over the same 40 samples agree with each other at 0.90 on relevancy
  (`../audit/void-judge-pass-1/judge_scores.json` against `../judge_scores.json`);
- the two evaluators agree with each other at 0.90 (`../audit/evaluator_2_scores.json`).

Of the 16 disagreements, 10 have the judge higher and 6 lower:

- **Ten are partial answers the judge scores 0.69 to 0.99.** The answer summarises the study the
  title names, but cannot give the effect or findings the title asks about, or mostly asks what
  the user wants. The brief scores this "~0.5 = partially answers it".
- **Four are partial answers the judge scores 0.0.** `ragas` multiplies by zero when all three of
  its generations flag the answer noncommittal. That gate is unstable: ar-089 scored 0.929 in pass
  1 and 0.0 in pass 2.
- **Two sit just under a band edge.**

The cause is the construct. `ragas` scores whether a question generated from the answer is about
the same subject as the user's question. The brief (`../evaluator_brief.md`, §2) scores "how
directly and completely the answer responds", and nothing in `ragas`'s score can see completeness.

## The change, fixed here

`CalibratedAnswerRelevancy` keeps everything it has today:
- the normalised query;
- the Arabic-aware question generation, three questions;
- the `bge-m3` embeddings;
- the mean cosine.

It replaces `ragas`'s all-noncommittal gate with a **coverage grade on the brief's own anchors**.
An LLM call, given the normalised question and the answer, classifies the answer as one of:
- `complete` (1.0): it squarely and completely answers the question;
- `partial` (0.5): it partly answers it, answers it amid unrelated material, or mostly asks the
  user what they want;
- `none` (0.0): it declines or does not address the question.

The grade is sampled three times and averaged. The score is the mean cosine times the mean grade.
The three values are the brief's anchors (1.0, ~0.5, 0.0), not values fitted to any sample.

## The sets

- **Development (40):** the 40 samples of `../evaluator_sheet.json`, against
  `../evaluator_scores.json`. `../audit/evaluator_2_scores.json` is reported beside it.
- **Held-out (40, disjoint):** grounded Arabic samples of the 2026-10-22 answers. They are drawn
  evenly from the 61 that are neither in the development set nor among the three rows being
  re-answered (ar-093, ar-094, ar-101). They are:

  ar-001, 004, 006, 009, 011, 014, 016, 019, 021, 024, 025, 030, 031, 035, 038, 040, 044, 045,
  049, 050, 053, 055, 058, 060, 063, 066, 069, 072, 074, 077, 080, 083, 085, 088, 090, 096, 098,
  103, 104, 107.

  A fresh blind AI evaluator scores `answer_relevancy` only, from the same brief, in an isolated
  directory, without seeing any judge score.

## The runs

The current metric and the coverage-weighted metric each run **three independent times** on both
sets. Agreement uses `tools.judge_validation.compare`'s three-band rule.

## Acceptance: all must hold, or the change is not adopted

- **A1:** each of the three coverage runs on the held-out set agrees with its rater at ≥ 0.70.
- **A2:** each of the three coverage runs on the development set agrees with
  `../evaluator_scores.json` at ≥ 0.70.
- **A3:** on the held-out set, the coverage metric's Spearman against the rater, averaged over its
  runs, is not lower than the current metric's, averaged over its runs.
- **A4:** on the held-out set, the coverage metric places at least as many judgments in the middle
  band as the current metric (mean over runs), and at least one. A metric that agrees by abandoning
  "partly relevant" fails.
- **A5:** on the held-out set, no more than 80% of the coverage metric's disagreements run in one
  direction (mean over runs).

## Iteration discipline

- The design above is developed against the development set only.
- The held-out set is scored once the design is frozen.
- If any criterion fails, at most one revised design may be developed, again on the development
  set only. It is then measured on the held-out set once more, three runs, and both outcomes are
  reported.
- No change is made in response to a held-out sample's individual scores.

## Afterwards, if adopted

- **The official measurement** follows the existing audit protocol:
  - a new pre-registration in `../audit/`;
  - `tools.judge_validation emit`, then `agree` against the reused blind evaluator scores;
  - V1 to V4.
- **The other three metrics** are not touched by this change. Their agreement in that pass is
  reported beside both earlier judge passes.
- **The floor and Tier 2:**
  - the population of the new metric is measured over every answer;
  - `tier2_answer_relevancy` is re-derived by the manifest's rule (founder, 2026-10-23);
  - Tier 2 is re-run in both languages.
