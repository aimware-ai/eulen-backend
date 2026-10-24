# Fitted coverage grade — how stable it is (2026-10-24)

Measured after adoption, from committed files only, with no judge call. Two questions:
1. Does Arabic `answer_relevancy` agreement hold at or above 0.70 from one pass to the next?
2. Is the Arabic `context_precision` move between Tier 2 v4 and v5 a regression?

## Arabic `answer_relevancy` agreement holds in every pass; its margin is one answer

The gate's sample is the 40 rated development answers (`../evaluator_scores.json`). Four passes
of the same instrument (`relevancy.INSTRUMENT` `10c847f741f7b05c`) exist over them:
- the three pre-registered development runs (`fitted_grades/dev_grades.json`, labels valued at
  `COVERAGE_GRADES`);
- the official pass at `9452944` (`../judge_scores.json`).

| Pass | Agreement |
|---|---|
| Development runs 1, 2, 3 | 0.725, 0.750, 0.750 |
| Official pass | 0.725 |

Every pass is at or above 0.70. So are the six on sets the fit never saw: held-out 0.80–0.825 and
fresh 0.79–0.83 (`fitted-grades-result.md`).

Where the disagreement sits:
- 27 answers agree in all four passes, 9 in none, and 4 flip.
- Drawing each answer's score from its own four passes, 200,000 times, puts a pass under 0.70
  (27 of 40) at about 1.2%, and exactly at 0.70 at about 11%.
- That estimate assumes answers vary independently within a pass. With four passes per answer
  it is coarse.

**Why the widest flip happens.** In `ar-029` the student gave a study's title. The answer says the
passage stops before the study's results, then gives the study's aim, method and sample, and
evidence from two other passages. The rater scored it 0.60, partial. The grade's `none` rule
("it declines (for example, says the material does not cover this)") fits it, and so does
`complete`. The judge chose `none` three times in run 1 and `complete` three times in run 3. The
normalised question was identical in all three runs, so the swing is the grade's, not the
rewrite's.

Tightening that rule changes `relevancy.INSTRUMENT` and needs its own pre-registered round.

## Arabic `context_precision` moved with its judge, not with the answers

Tier 2 Arabic `context_precision` was 0.868 in `eval/launch/tier2_calibration_v4_ar.json` and
0.803 in `tier2_calibration_v5_ar.json`. Nothing that feeds the precision judge changed between
their commits (`4c4f8ed`, `9452944`):
- the `tier2.py` diff removes only the embedding path;
- the configuration diff is the trusted-proxy setting;
- the lockfile moved only `brotli` and `virtualenv`.

Three re-answered rows (ar-093, ar-094, ar-101) can move a 104-answer mean by at most 0.029.

Three passes of the unchanged precision judge exist over the same 40 rated answers, none of them
re-answered. Their means span 0.795–0.885, wider than the v4-to-v5 move, while their agreement
with the rater stays at 0.875–0.95. So the move is the judge's pass-to-pass variation. Faithfulness
varies in the same way (`OPERATIONS.md`, the Arabic Tier-2 judge gate).

## Scripts and output

`stability.py` (SHA-256 `d0393d09dbcbe6c4d25f51b2d6b751a3245903e53c026ba41615fa9a061b9641`), run from the worktree root as
`python -I stability.py <worktree>`:

```python
"""How stable is Arabic answer_relevancy agreement on the gated set?

Four passes of the same instrument over the same 40 rated answers: the three pre-registered
development runs (labels, valued at the fitted grades) and the official pass at 9452944. The
spread is measured, then the per-answer pass scores are resampled to estimate how often a new
pass would land under 0.70. Reads committed files only; no judge call.
"""

import json
import random
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from eulen.knowledge.evaluation.relevancy import COVERAGE_GRADES  # noqa: E402
from tools.judge_validation import band  # noqa: E402

root = Path(sys.argv[1]) / "eval" / "gold" / "v2" / "validation"
rater = {
    row["pair_id"]: row["value"]
    for row in json.loads((root / "evaluator_scores.json").read_text(encoding="utf-8"))["scores"]
    if row["metric"] == "answer_relevancy"
}
dev = json.loads((root / "relevancy" / "fitted_grades" / "dev_grades.json").read_text(encoding="utf-8"))
passes = []
for run in dev["runs"]:
    passes.append(
        {
            pid: statistics.fmean(COVERAGE_GRADES[g] for g in sample["grades"])
            for pid, sample in run["samples"].items()
        }
    )
official = {
    row["pair_id"]: row["value"]
    for row in json.loads((root / "judge_scores.json").read_text(encoding="utf-8"))["scores"]
    if row["metric"] == "answer_relevancy"
}
passes.append(official)
names = ["dev run 1", "dev run 2", "dev run 3", "official 9452944"]

ids = sorted(rater)
assert all(set(ids) == set(p) for p in passes), "every pass scores the same 40 answers"
print(f"{len(ids)} rated answers, rater mean {statistics.fmean(rater.values()):.4f}")
for name, scores in zip(names, passes, strict=True):
    matches = sum(band(scores[i]) == band(rater[i]) for i in ids)
    print(
        f"  {name}: {matches}/40 = {matches / 40:.3f}, judge mean "
        f"{statistics.fmean(scores.values()):.4f}"
    )

agree_counts = {i: sum(band(p[i]) == band(rater[i]) for p in passes) for i in ids}
tally = Counter(agree_counts.values())
print("answers by passes agreeing (of 4):", {k: tally[k] for k in sorted(tally)})
flippers = [i for i in ids if 0 < agree_counts[i] < 4]
print("answers that flip between passes:", flippers)
for i in flippers:
    print(f"    {i}: rater {rater[i]:.2f}, passes {[round(p[i], 3) for p in passes]}")

need = 28  # 0.70 of 40
rng = random.Random(20261024)
draws = 200_000
counts = Counter()
for _ in range(draws):
    counts[sum(band(rng.choice(passes)[i]) == band(rater[i]) for i in ids)] += 1
below = sum(n for c, n in counts.items() if c < need)
print(
    f"resampled passes ({draws}): agreement count distribution "
    f"{ {c: round(n / draws, 4) for c, n in sorted(counts.items())} }"
)
print(f"P(agreement < 0.70) = {below / draws:.4f}")
```

```text
40 rated answers, rater mean 0.7013
  dev run 1: 29/40 = 0.725, judge mean 0.7092
  dev run 2: 30/40 = 0.750, judge mean 0.7221
  dev run 3: 30/40 = 0.750, judge mean 0.7379
  official 9452944: 29/40 = 0.725, judge mean 0.7371
answers by passes agreeing (of 4): {0: 9, 1: 1, 3: 3, 4: 27}
answers that flip between passes: ['ar-029', 'ar-037', 'ar-095', 'ar-097']
    ar-029: rater 0.60, passes [0.0, 0.333, 1.0, 0.667]
    ar-037: rater 0.60, passes [0.817, 0.65, 0.65, 0.65]
    ar-095: rater 0.60, passes [0.65, 0.65, 0.65, 1.0]
    ar-097: rater 0.75, passes [0.767, 0.65, 0.767, 0.767]
resampled passes (200000): agreement count distribution {27: 0.0118, 28: 0.1091, 29: 0.3501, 30: 0.4235, 31: 0.1054}
P(agreement < 0.70) = 0.0118
```

`passes.py` (SHA-256 `681c7d238ebbc6ba5adbc93c948d7259c53efec3074374f675574c06076f2745`), run as `python -I passes.py eval/gold/v2/validation`:

```python
"""Pass-to-pass variation of the unchanged judges over the same 40 rated Arabic answers."""

import json
import statistics
import sys
from pathlib import Path

validation = Path(sys.argv[1])
passes = {
    "2026-10-22 (cosine era)": validation / "archive-2026-10-22-cosine" / "judge_scores.json",
    "2026-10-24 (fitted grade)": validation / "judge_scores.json",
}
for extra in sorted((validation / "audit").glob("**/*judge_scores*.json")):
    passes[f"audit {extra.relative_to(validation / 'audit').as_posix()}"] = extra

tables = {}
for name, path in passes.items():
    scores = json.loads(path.read_text(encoding="utf-8"))["scores"]
    tables[name] = {(row["pair_id"], row["metric"]): row["value"] for row in scores}
    print(name, len(tables[name]), "scores")

names = list(tables)
for metric in ("context_precision", "context_recall", "faithfulness"):
    print(f"\n{metric}")
    for name in names:
        values = [v for (pid, m), v in tables[name].items() if m == metric and v is not None]
        print(f"  {name}: mean {statistics.fmean(values):.4f} over {len(values)}")
    a, b = tables[names[0]], tables[names[1]]
    common = [k for k in a if k[1] == metric and k in b and a[k] is not None and b[k] is not None]
    diffs = [b[k] - a[k] for k in common]
    moved = sum(1 for d in diffs if abs(d) > 0.2)
    print(
        f"  {names[1]} minus {names[0]}: mean {statistics.fmean(diffs):+.4f}, "
        f"mean |diff| {statistics.fmean(abs(d) for d in diffs):.4f}, "
        f"{moved} of {len(diffs)} samples moved by more than 0.2"
    )
```

```text
2026-10-22 (cosine era) 160 scores
2026-10-24 (fitted grade) 160 scores
audit void-judge-pass-1/judge_scores.json 159 scores

context_precision
  2026-10-22 (cosine era): mean 0.8074 over 40
  2026-10-24 (fitted grade): mean 0.8845 over 40
  audit void-judge-pass-1/judge_scores.json: mean 0.7945 over 40
  2026-10-24 (fitted grade) minus 2026-10-22 (cosine era): mean +0.0771, mean |diff| 0.0784, 3 of 40 samples moved by more than 0.2

context_recall
  2026-10-22 (cosine era): mean 0.8200 over 40
  2026-10-24 (fitted grade): mean 0.8200 over 40
  audit void-judge-pass-1/judge_scores.json: mean 0.8450 over 40
  2026-10-24 (fitted grade) minus 2026-10-22 (cosine era): mean +0.0000, mean |diff| 0.0500, 2 of 40 samples moved by more than 0.2

faithfulness
  2026-10-22 (cosine era): mean 0.7656 over 40
  2026-10-24 (fitted grade): mean 0.7778 over 40
  audit void-judge-pass-1/judge_scores.json: mean 0.7880 over 39
  2026-10-24 (fitted grade) minus 2026-10-22 (cosine era): mean +0.0121, mean |diff| 0.0886, 3 of 40 samples moved by more than 0.2
```
