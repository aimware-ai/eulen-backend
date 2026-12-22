# The unfinished regeneration of 2026-12-16

CI run 49891074186 regenerated the gold answers on the V4.1-Flash-1214 path and stopped at 96 of
106 English pairs, with no Arabic pair asked: ten English pairs were refused `window_exhausted`
(`generation-en-part1.json`). The cause is fixed (25332576). The run was not finished, and the
founder has ruled out resuming it.

These answers are kept because they were paid for and are valid. All 609 of their citations verify,
and 84 of the 96 cite the gold passage. They are not `v2/answers.jsonl`, which holds the complete
2026-12-12 generation: a gate over these alone would check no Arabic answer.

`audit/preregistration.md` belongs to this run and is unchanged. The paths it names are relative to
`validation/`, where it was written.

**If the founder allows the run to finish:**

1. Archive the current generation's record (`generation.json`, `generation-run/`, `claims/`) in
   `validation/archive-2026-12-12/`. Its answers stay in the history at a06502f5.
2. Move `answers.jsonl` from here to `v2/`, and `audit/` to `validation/`.
3. Dispatch `answer_generation=resume`, which answers only the 115 pairs the file lacks.
4. Update the figures in `tests/tools/test_evidence_evaluation.py` (`TestCommittedRecord`).
