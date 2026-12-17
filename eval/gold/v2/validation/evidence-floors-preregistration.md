# Evidence floors — pre-registration

Written 2026-12-12. These floors were set by judgment, as asked on 2026-12-12, before the
regenerated answers were measured. They are recorded here and in `../manifest.json` before any
measurement of those answers exists, so no floor below was chosen after seeing a number.

## The floors

| Manifest key | Floor | What it measures | Gate |
| --- | --- | --- | --- |
| *(in code)* `citation_integrity` | 1.0 | released citations that `citations.verify` accepts | Tier 1, every merge |
| `evidence_reference_cited` | 0.70 | of the answers whose passages held the gold supporting quote, the share that rested a verified citation on that passage | Tier 1, every merge |
| `claims_citation_alignment` | 0.90 | the mean, over verified citations, of the share of decisive trials that found the sentence supported by the passage it cites | `tools.evidence_judge judge`, each release |
| `claims_claim_support` | 0.80 | the mean, over answers, of the share of the answer's factual claims fully supported by a citation in their own sentence | `tools.evidence_judge judge`, each release |

Both judgments are also held to the existing `tier2_min_coverage` (0.90) per language and
metric, as Tier 2 is. A mean says nothing about how much of the work it covers.

## Why these numbers

The floors are set by what each failure costs a student, not 0.10 below a measured value. That
is the rule the Tier-2 floors follow, and it cannot be used here: no answer from the current
configuration has been measured. A floor derived from the stale answers would describe models
and code that no longer serve.

- **`citation_integrity` at 1.0 is not a choice.** §10.12 says a failing citation never reaches
  a student. A released answer that holds one makes that sentence false.
- **`claims_citation_alignment` at 0.90.** This measures the most serious failure the product's
  own checks cannot see: a citation that names a real passage for a claim the passage does not
  make. A student who checks the citation finds the quoted words and has no reason to doubt the
  sentence around them. On a study assistant, more than one such citation in ten would make every
  citation suspect.
  - 0.90 is not 1.0 because the judge itself errs. The validated Tier-2 judge agreed with its
    second rater on 0.8438 of judgments. A floor at 1.0 would gate on judge noise.
  - 0.90 is the same tolerance `tier2_min_coverage` already grants a judge.
- **`claims_claim_support` at 0.80.** This is stricter per item than alignment, and more items
  fail it for reasons that are not falsehoods:
  - a synthesising sentence that joins two cited facts;
  - a claim backed by a citation in the next sentence rather than its own;
  - a claim scored `partly`, which counts as not fully supported.

  A fifth of an answer's claims resting on nothing visible beside them is the most a student can
  be asked to take on trust. Below that, the answer is no longer mainly grounded.
- **`evidence_reference_cited` at 0.70.** This counts an omission, not a misstatement: the
  answer was given the passage the question is about and cited another. That is serious, because
  the student is sent to the wrong place. It is less serious than a false citation, so the floor
  sits below alignment's.
  - The audit also counts as a miss an answer that cites a neighbouring chunk of the same paper.
    The gold set labels one chunk per pair, and the audit cannot tell that neighbour from a wrong
    source. 0.30 of slack covers that and leaves a real gap visible.
  - Every answer that misses is named in the breach and in `reference_not_cited`, so a run that
    fails can be read answer by answer.

## What a measurement can and cannot do to them

- The floors are not lowered to fit a measurement. If a measured value on the regenerated answers
  falls below its floor, that is a finding about the product. It goes to the founder with the
  failing answers named, and only the founder decides whether the floor or the product changes.
- If a measured value clears its floor by more than 0.15, the floor may be raised toward the
  codebase's usual margin of 0.10 below the worse language. That change, too, goes to the founder
  and is not made in code alone.
- Arabic is held to these floors only after its validation: Tier 2's for the Tier 1 audit, which
  needs none, and a human rater's for both judgments (`tools.evidence_judge`, founder decision
  2026-12-12). Until then Arabic is refused, not scored.

## Measured on the answers these floors replace (for scale only)

The committed `answers.jsonl` dates from 2026-10-22 and predates the 2026-10-23 bare-number rule
and the 2026-11-06 provider change. On it, `reference_cited` is en 0.372 (32 of 86) and ar 0.605
(46 of 76). Both are under 0.70, so Tier 1 breaches on that file. This is intended: the answers
are stale, and the PR that brings these floors does not merge on them.
