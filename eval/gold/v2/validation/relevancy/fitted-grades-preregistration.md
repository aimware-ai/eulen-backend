# Fitted coverage grades — pre-registration

Written 2026-10-24, before any grade described here has been produced. Founder decision 2026-10-24:
a new pre-registered round, after `coverage-preregistration.md` (both designs failed) and
`rater-check-result.md` (no context effect).

## Why

Design 2 grades how completely an answer answers, on five levels, and orders answers well:
Spearman 0.84–0.90 on both sets, against 0.26–0.29 for the current metric on the held-out set.
Its values were fixed at the brief's anchors (complete 1.0, mostly 0.75, partial 0.5, slight 0.25,
none 0.0). On the development samples, three raters agree with each other at 0.875–0.90, and all
three score partial answers 0.55–0.80. Design 2 scores those answers lower, and agrees with the three raters at 0.525–0.70.
This round asks whether values fitted to those raters on the development set alone hold on
answers the fit never saw.

## What is fixed now

- **The grade.** `CalibratedAnswerRelevancy` on this branch: the question is normalised as on
  `main`, then graded `strictness` (3) times with `COVERAGE_INSTRUCTION`, which is design 2's
  instruction verbatim. The score is the mean of the three grades' values. Code: this commit's
  `eulen/knowledge/evaluation/relevancy.py`.
- **The runs.** `rel_grades.py` (appendix A) runs each sheet three times through
  `tier2.build_judge`'s metric and records every grade label. It scores nothing.
- **The fit.** `rel_fit.py fit` (appendix B):
  - `complete` stays 1.0 and `none` stays 0.0, the brief's anchors.
  - `slight` ≤ `partial` ≤ `mostly` are searched on a 0.05 grid in [0, 1].
  - The fit minimises, over the three development runs, the summed squared difference between the
    judge's value and the mean of the three development raters' values. The raters are
    `../evaluator_scores.json`, `../audit/evaluator_2_scores.json` and
    `coverage_runs/devcheck_rater_scores.json`.
  - Ties go to the values nearest (0.25, 0.5, 0.75).
  - **One fit, never revised.**
- **The order.**
  1. This file and the code are committed and pushed.
  2. The development set (`../evaluator_sheet.json`, 40 samples) is graded three times.
  3. The values are fitted. They are committed and pushed, with the development grades and the
     fresh rater's scores, before any held-out or fresh grade exists.
  4. The held-out and fresh sets are graded three times each and scored with those values.
- **The sets.**
  - Development: the 40 of `../evaluator_sheet.json`.
  - Held-out: the 40 of `coverage_runs/heldout_ids.json`, against
    `coverage_runs/heldout_rater_scores.json`.
  - Fresh: the 24 grounded Arabic answers in neither set.
    `judge_validation.load_samples` drops ar-027, which retrieved nothing.
    The ids: ar-003, ar-008, ar-012, ar-017, ar-022, ar-028, ar-033, ar-036, ar-042, ar-047, ar-052, ar-057, ar-062, ar-067, ar-071, ar-076, ar-081, ar-086, ar-091, ar-093, ar-094, ar-099, ar-101, ar-106.
    A new blind AI evaluator (Claude Opus, fresh context) scores `answer_relevancy` alone on them,
    from `../evaluator_brief.md`, in an isolated directory. No grade is shown to it.

## Acceptance — every criterion must hold

| | Criterion |
|---|---|
| **C1** | Development: each of the three runs agrees with `../evaluator_scores.json` (the official reference) at ≥ 0.70. This is in-sample, so necessary but not sufficient. |
| **C2** | Held-out: each of the three runs agrees with the held-out rater at ≥ 0.70. |
| **C3** | Fresh: each of the three runs agrees with the fresh rater at ≥ 0.70, which is at least 17 of 24. |
| **C4** | Held-out: mean Spearman ≥ the current metric's, 0.272 (`coverage_runs/current_heldout.json`). |
| **C5** | Held-out: each run puts ≥ 4 samples in the middle band, the current metric's mean (4, 5, 3). A fit that empties the middle band fails here, whatever its agreement. |
| **C6** | Held-out and fresh pooled (64 samples), each run: where there are ≥ 5 disagreements, at most 80% go in one direction. |

Agreement, Spearman and bands are `tools.judge_validation`'s (`compare`, `band`).

## What the outcomes mean

- **All six hold.** The fitted grade is adopted for `answer_relevancy`, in both languages, since
  the metric is shared. Adoption means:
  - an official judge pass on the development set (`judge_validation`), giving the published
    agreement;
  - re-running Tier 2;
  - re-deriving `tier2_answer_relevancy`'s floor by the existing rule (0.10 beneath the worse
    language's population).
  The other three metrics' judges do not change. Before merging, the founder decides the judge
  embedding model (`tier2.JUDGE_EMBEDDING_MODEL`, decided 2026-10-03), which this metric would no
  longer use.
- **Any criterion fails.** Nothing is adopted and the current metric stays. The grades, values
  and scores are committed and reported as measured.

## Appendix A — `rel_grades.py` (SHA-256 `61d99d27a76acb823d3bc763c0158532c22e430d2714d5f6eb724c8108811a9f`)

```python
"""Repeated coverage-grade runs over one sheet; records every grade label, scores nothing.

usage: python rel_grades.py <sheet.json> <runs> <out.json>

The judge is `tier2.build_judge`'s `answer_relevancy` metric, the path Tier 2 and the judge
validation use, and each sample goes through exactly the calls its `ascore` makes:
`normalise`, then `grades`. Values are applied afterwards, from the labels, so the fit
(fitted-grades-preregistration.md) never needs the judge again. Nothing here writes a
spend row.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

from config import Environment, load_settings
from eulen.knowledge.evaluation import tier2
from tools import clients

sheet_path, runs, out_path = sys.argv[1:4]
sheet = json.loads(Path(sheet_path).read_text(encoding="utf-8"))
settings = load_settings(Environment.LOCAL)
client = tier2.MeasuredClient(clients.model(settings))
metric = tier2.build_judge(
    client=client.client, model=settings.inference_model, embedding_model=tier2.JUDGE_EMBEDDING_MODEL
)[tier2.ANSWER_RELEVANCY]
gate = asyncio.Semaphore(6)


async def one(sample: dict) -> dict | None:
    async with gate:
        try:
            question = await metric.normalise(sample["question"])
            grades = await metric.grades(question, sample["answer"])
        except Exception as error:  # recorded, never hidden
            print(f"{sample['pair_id']}: {type(error).__name__}: {str(error)[:160]}", file=sys.stderr)
            return None
        return {"question": question, "grades": list(grades)}


async def main() -> None:
    record = {"sheet": sheet_path, "strictness": metric.strictness, "runs": []}
    for run in range(int(runs)):
        started = time.monotonic()
        results = await asyncio.gather(*(one(sample) for sample in sheet["samples"]))
        graded = {
            sample["pair_id"]: result
            for sample, result in zip(sheet["samples"], results, strict=True)
            if result is not None
        }
        record["runs"].append(
            {
                "run": run + 1,
                "seconds": round(time.monotonic() - started),
                "graded": len(graded),
                "ungraded": len(results) - len(graded),
                "samples": graded,
            }
        )
        print(json.dumps({"run": run + 1, "graded": len(graded), "ungraded": len(results) - len(graded)}))
    record["usage"] = client.usage.as_json()
    Path(out_path).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


asyncio.run(main())
```

## Appendix B — `rel_fit.py` (SHA-256 `d1efa8858bab0f09b7c24982603645170e94dfeae70711f4f976ff1492c6558e`)

```python
"""Fit the coverage grades' values on the development set, or score grade runs with given values.

usage:
  python rel_fit.py fit <dev_grades.json> <out.json> <rater.json> [<rater.json> ...]
  python rel_fit.py score <grades.json> <rater.json> <slight> <partial> <mostly> <out.json>

fit: `complete` is 1.0 and `none` is 0.0 (the brief's anchors). `slight`, `partial` and
`mostly` are searched over 0.00, 0.05, ..., 1.00 with slight <= partial <= mostly. The fitted
values minimise the sum, over every run and every graded sample, of the squared difference
between the judge's value (the mean of its grades' values) and the mean of the given raters'
`answer_relevancy` values for that sample. Ties go to the values nearest (0.25, 0.5, 0.75),
then to the lexicographically smallest.

score: each run's agreement and Spearman by `judge_validation.compare`, its three-band counts
by `judge_validation.band`, and its disagreements by direction, against one rater.
"""

import json
import math
import sys
from pathlib import Path

from tools import judge_validation as jv

BRIEF = (0.25, 0.5, 0.75)
GRID = [step / 20 for step in range(21)]


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def relevancy(path: str) -> dict[str, float]:
    return {
        row["pair_id"]: float(row["value"])
        for row in load(path)["scores"]
        if row["metric"] == "answer_relevancy"
    }


def values_of(run: dict, slight: float, partial: float, mostly: float) -> dict[str, float]:
    worth = {"complete": 1.0, "mostly": mostly, "partial": partial, "slight": slight, "none": 0.0}
    return {
        pair_id: sum(worth[grade] for grade in graded["grades"]) / len(graded["grades"])
        for pair_id, graded in run["samples"].items()
    }


def score_run(values: dict[str, float], rater: dict[str, float]) -> dict:
    judged = [{"pair_id": p, "metric": "answer_relevancy", "value": v} for p, v in values.items()]
    rated = [{"pair_id": p, "metric": "answer_relevancy", "value": v} for p, v in rater.items()]
    per = jv.compare(judged, rated)["per_metric"]["answer_relevancy"]
    lower = sum(1 for p, v in values.items() if jv.band(v) < jv.band(rater[p]))
    higher = sum(1 for p, v in values.items() if jv.band(v) > jv.band(rater[p]))
    return {
        "agreement": per["agreement"],
        "spearman": per["spearman"],
        "judge_mean": per["judge_mean"],
        "rater_mean": per["evaluator_mean"],
        "bands": {
            name: sum(1 for v in values.values() if jv.band(v) == index)
            for index, name in enumerate(("low", "middle", "high"))
        },
        "judge_lower": lower,
        "judge_higher": higher,
        "values": {p: round(v, 4) for p, v in sorted(values.items())},
    }


def fit(grades_path: str, out_path: str, rater_paths: list[str]) -> None:
    grades = load(grades_path)
    raters = [relevancy(path) for path in rater_paths]
    target = {p: sum(r[p] for r in raters) / len(raters) for p in raters[0]}
    best: tuple | None = None
    for slight in GRID:
        for partial in GRID:
            if partial < slight:
                continue
            for mostly in GRID:
                if mostly < partial:
                    continue
                sse = 0.0
                for run in grades["runs"]:
                    for p, v in values_of(run, slight, partial, mostly).items():
                        sse += (v - target[p]) ** 2
                key = (round(sse, 9), math.dist((slight, partial, mostly), BRIEF), (slight, partial, mostly))
                if best is None or key < best:
                    best = key
    assert best is not None
    slight, partial, mostly = best[2]
    official = relevancy(rater_paths[0])
    record = {
        "fitted": {"complete": 1.0, "mostly": mostly, "partial": partial, "slight": slight, "none": 0.0},
        "sse": best[0],
        "target": "mean of " + ", ".join(rater_paths),
        "dev_runs_against_" + rater_paths[0]: [
            score_run(values_of(run, slight, partial, mostly), official) for run in grades["runs"]
        ],
    }
    Path(out_path).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(record["fitted"]), "sse", record["sse"])
    for run in record["dev_runs_against_" + rater_paths[0]]:
        print(json.dumps({k: v for k, v in run.items() if k != "values"}))


def score(grades_path: str, rater_path: str, slight: str, partial: str, mostly: str, out_path: str) -> None:
    grades, rater = load(grades_path), relevancy(rater_path)
    runs = [
        score_run(values_of(run, float(slight), float(partial), float(mostly)), rater)
        for run in grades["runs"]
    ]
    Path(out_path).write_text(
        json.dumps({"grades": grades_path, "rater": rater_path, "values": [slight, partial, mostly], "runs": runs}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    for run in runs:
        print(json.dumps({k: v for k, v in run.items() if k != "values"}))


if sys.argv[1] == "fit":
    fit(sys.argv[2], sys.argv[3], sys.argv[4:])
else:
    score(*sys.argv[2:8])
```
