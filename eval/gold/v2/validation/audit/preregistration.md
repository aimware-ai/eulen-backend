# Evaluator audit — pre-registration

Written 2026-12-16, while CI run 49891074186 regenerates `eval/gold/v2/answers.jsonl` on the
V4.1-Flash-1214 serving path. No judge or evaluator has scored this generation's sample. The
founder asked on 2026-12-16 for separate blind AI evaluators for the Arabic Tier 2 validation of
the regenerated answers.

The protocol is the one the 2026-10-22 measurement ran under:
`archive-2026-10-22/audit/preregistration.md` (SHA-256
`f01a76193c3015487924ad5f2955fa53b0ac9a2ad3d83523a3dee365da498f37`). The following carry over
unchanged:
- the four voiding criteria V1 to V4, with their thresholds;
- what follows from each outcome;
- what is reported but not decisive;
- the procedure.

Only the following differs.

- **The answers are those of run 49891074186.** The judge side is the `tools.judge_validation
  emit` that run makes over the 40 Arabic samples it draws from them. The sheet the evaluators
  score must be byte-identical to the one that `emit` wrote, or V1 fires.
- **The V3 samples are the samples at sheet positions 0, 4, 8, ..., 36** (zero-based; 40
  judgments), as before. The sheet is drawn deterministically from the answers and carries no
  score, so the ten ids follow from it. They are named in `result.md`.
- **The brief is `../evaluator_brief.md` as committed** (SHA-256
  `1892777b520b9d100e9d9b391b8b8f8cadfba4041d6cf97b47c4f350a0a0d8a4`). V1 fires if it changes
  while any rater works.
- **The raters are separate fresh-context agents.** Each works in a directory that holds only:
  - the brief and the sheet; or
  - for the V3 repeat, the brief and its ten samples; or
  - for the V4 reviewer, the material `archive-2026-10-22/audit/preregistration.md` names.

  Each agent's tool calls are read from its transcript for V1.
- **What this cannot establish is unchanged.** Every rater is an AI model of one family, not a
  human. §32.45's "human-scored" wording stays unmet, as `judge_agreement.json` records.
