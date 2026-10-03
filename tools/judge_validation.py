"""§32.45's Arabic judge validation: the measurement `judge_agreement.json` records.

```
uv run python -m tools.judge_validation emit          # score the sample with the judge
uv run python -m tools.judge_validation agree         # compare, and write the file
uv run python -m tools.judge_validation population    # answer relevancy over every answer
```

**Why this tool exists rather than a flag on `retrieval_eval`.** §32.45 obliges the
Arabic judge configuration to be "validated against a human-scored sample and its
agreement rate published" before any Arabic Tier-2 number is treated as evidence, and
`tier2.require_validated_judge` enforces that by refusing the run. The refusal protects
*reported Tier-2 numbers*; it is not a claim that the judge may never be executed. This
tool is the validation the gate demands, so it deliberately does not call
`require_validated_judge` — a gate that blocked its own validation could never be opened.

**The two sides being compared.** The production judge is whatever `INFERENCE_MODEL`
names, driven through `tier2.build_judge` — the same four metrics, the same client, the
same call shapes Tier 2 uses, because `score_one` is the function Tier 2 itself calls. The
second side is an independent evaluator that scores the same samples from the same
evidence, without seeing the judge's scores.

**The methodology below is fixed before any score exists.** That ordering is the whole
point: a statistic chosen after seeing the numbers is a statistic chosen to clear 0.7.

*Sampling.* Arabic samples only — §32.45's obligation is specifically about Arabic, and
`require_validated_judge` exempts English because the judge prompts and the models behind
them are published in English. The sample is drawn deterministically by even spacing over
the pair ids in sorted order, so it is reproducible from the same `answers.jsonl` and does
not favour whichever topics happen to sit at the front of the set.

*Grounded samples only, and why that is not a thumb on the scale.* Three of the four
metrics — faithfulness, context precision and context recall — are questions **about the
retrieved contexts**, and a turn that retrieved nothing cannot answer them: every rater
scores zero, and zeros that agree trivially would raise the published rate while measuring
nothing about whether the judge reads Arabic well. A sample with no contexts cannot
discriminate a calibrated judge from a miscalibrated one, so it is excluded before either
side scores anything. The count excluded is reported, because a validation measured over
half the set should say so.

*The statistic.* Agreement is the **proportion of judgments on which the two raters place
a sample in the same band**, over three bands — low `[0, 1/3)`, medium `[1/3, 2/3)`, high
`[2/3, 1]`. A judgment is one `(sample, metric)` pair, and only judgments both raters
scored are counted.

Banding rather than a correlation coefficient, because that is what
`MINIMUM_AGREEMENT`'s own stated meaning asks for: "seven in ten is the floor at which a
judge and a human are describing the same thing rather than correlating by chance on a
binary-ish scale". Seven in ten of *what* has to be a countable event, and a proportion of
matching judgments is one. Three bands rather than a tolerance window because a window
width is a free parameter that could be widened until the gate opened; thirds are fixed by
the `[0, 1]` scale itself.

*What is reported alongside, and never thresholded.* Per-metric agreement, Spearman's rank
correlation, the mean absolute difference, and how concentrated each rater's scores are.
These are diagnostics: a headline carried by a metric both raters answer almost identically
is visible in the breakdown rather than hidden by the average.

`concentration` is the share of a rater's judgments sitting on its single most common
value, and `degenerate` is true once either side passes `CONCENTRATION_CEILING`. A metric
can have two distinct values and still be telling you nothing — thirty-nine identical
answers and one exception is not a scale, and agreement about it is agreement about
arithmetic rather than about reading Arabic.

**Raw evidence is preserved.** Every per-sample score from both sides is written under
`validation/`, so the published rate can be recomputed by anyone who doubts it.

**Its spend is §18.9 Group D, `activity = retrieval_eval_tier2`** (§32.72). `emit` drives the
production judge against the configured provider — the same metrics, the same client, the same
call shapes — so it is the same activity as a scored Tier-2 run and reaches §25.2's stream
through the same in-application path, `tools/retrieval_eval.record_tier2_spend`. A validation is
the judge being run, not a different kind of call, and recording it anywhere else would split one
activity's cost across two places.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import math
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.evaluation import tier2
from tools import clients
from tools.retrieval_eval import record_tier2_spend

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent

EXIT_OK: Final = 0
EXIT_BELOW_FLOOR: Final = 1
EXIT_UNRUNNABLE: Final = 2

VALIDATION_DIR: Final = "validation"
JUDGE_SCORES: Final = "judge_scores.json"
EVALUATOR_SHEET: Final = "evaluator_sheet.json"
EVALUATOR_SCORES: Final = "evaluator_scores.json"
AGREEMENT_EVIDENCE: Final = "agreement.json"

DEFAULT_SAMPLE: Final = 40
"""How many Arabic samples the validation is measured over.

Forty samples across four metrics is 160 judgments — enough that the proportion is not
dominated by a handful of items, and small enough that a second rater can score every one
of them attentively rather than skimming 424. §32.45 fixes no sample size.
"""

RELEVANCY_DIR: Final = "relevancy"
POPULATION_MARGIN: Final = 0.10
"""How far beneath the worse language's mean `tier2_answer_relevancy` sits (§22.1): the margin
every Tier-2 floor is set with (`manifest.json`, `tier2_thresholds_note`)."""

BANDS: Final[tuple[float, float]] = (1 / 3, 2 / 3)
"""The two cut points that make three bands of the `[0, 1]` scale."""

CONCENTRATION_CEILING: Final = 0.9
"""The share of one value above which a metric stops discriminating.

Nine in ten judgments landing on the same score means the metric is very nearly a constant,
and two raters agreeing about a constant have demonstrated nothing about each other. A
diagnostic rather than a gate: it changes no rate and blocks nothing, it only stops a
breakdown from reading as though every metric contributed equally.
"""


def band(value: float) -> int:
    """Which of the three bands a score falls in."""
    if value < BANDS[0]:
        return 0
    if value < BANDS[1]:
        return 1
    return 2


def _validation_dir(directory: Path) -> Path:
    path = directory / VALIDATION_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_samples(
    directory: Path, *, grounded_only: bool = True, language: str | None = gold_set.ARABIC
) -> tuple[tier2.Sample, ...]:
    """The samples from the generation pass in `language` — every language for `None` — in
    pair-id order.

    `grounded_only` drops the turns that retrieved nothing — see this module's docstring
    for why a sample with no contexts cannot discriminate between judges.
    """
    path = directory / "answers.jsonl"
    if not path.exists():
        return ()
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    arabic = [row for row in rows if language is None or row["language"] == language]
    if grounded_only:
        arabic = [row for row in arabic if row["retrieved_contexts"]]
    arabic.sort(key=lambda row: str(row["pair_id"]))
    return tuple(
        tier2.Sample(
            pair_id=str(row["pair_id"]),
            language=str(row["language"]),
            question=str(row["question"]),
            answer=str(row["answer"]),
            retrieved_contexts=tuple(str(value) for value in row["retrieved_contexts"]),
            reference=str(row["reference"]),
        )
        for row in arabic
    )


def rated_sample(
    directory: Path, samples: tuple[tier2.Sample, ...]
) -> tuple[tier2.Sample, ...] | None:
    """The samples the second rater scored, where it has scored any — else `None`.

    The rater's side is collected once and never re-elicited, so a re-validation (a changed
    judge or embedding model) must put the judge to exactly those samples. Drawing afresh
    would compare the two raters on different samples wherever the set had changed since —
    gold v2's removal of one pair shifts nine of forty — and silently shrink the judgments
    the rate rests on. A rated sample no longer in the set is refused rather than dropped.
    """
    path = directory / VALIDATION_DIR / EVALUATOR_SCORES
    if not path.exists():
        return None
    rated = {str(score["pair_id"]) for score in json.loads(path.read_text("utf-8"))["scores"]}
    found = tuple(sample for sample in samples if sample.pair_id in rated)
    missing = rated - {sample.pair_id for sample in found}
    if missing:
        raise ValueError(f"the rater scored samples the set no longer holds: {sorted(missing)}")
    return found


def draw(samples: tuple[tier2.Sample, ...], size: int) -> tuple[tier2.Sample, ...]:
    """`size` samples, evenly spaced over the ordered set.

    Deterministic and reproducible: the same `answers.jsonl` yields the same sample, with
    no seed to mislay and no clustering on whichever topics sort first.
    """
    if size >= len(samples):
        return samples
    step = len(samples) / size
    return tuple(samples[int(index * step)] for index in range(size))


async def emit(directory: Path, *, size: int) -> tuple[int, dict[str, Any]]:
    """Score the sample with the production judge and write the evaluator's sheet."""
    samples = load_samples(directory)
    every = load_samples(directory, grounded_only=False)
    if not samples:
        return EXIT_UNRUNNABLE, {
            "error": (
                "No grounded Arabic rows in answers.jsonl. Run "
                "`python -m tools.gold_answers` first — Tier 2 judges answers, and three "
                "of its four metrics are questions about retrieved contexts."
            ),
            "arabic_rows": len(every),
        }

    settings = load_settings(Environment.LOCAL)
    # A key is part of being configured: the SDK refuses to build a client without one,
    # which would otherwise surface as its traceback rather than this refusal.
    if (
        settings.inference_base_url is None
        or settings.inference_model is None
        or not settings.inference_api_key
    ):
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}

    try:
        rated = rated_sample(directory, samples)
    except ValueError as gone:
        return EXIT_UNRUNNABLE, {"error": str(gone)}
    drawn = rated if rated is not None else draw(samples, size)
    client = tier2.MeasuredClient(clients.model(settings))
    try:
        metrics = tier2.build_judge(
            client=client.client,
            model=settings.inference_model,
            embedding_model=settings.embedding_model,
        )
    except tier2.MetricsUnavailableError as unavailable:
        # A validation measured over a narrower metric set than Tier 2 runs would certify a
        # judge that was never asked the question the gate asks.
        return EXIT_UNRUNNABLE, {"error": str(unavailable)}

    scores: list[dict[str, Any]] = []
    spend: dict[str, object] = {}
    try:
        for sample in drawn:
            for name, metric in metrics.items():
                value = await tier2.score_one(name, metric, sample)
                if value is not None:
                    scores.append({"pair_id": sample.pair_id, "metric": name, "value": value})
    finally:
        # §32.72: these are Tier-2 judge calls against the configured provider, so their
        # tokens are `retrieval_eval_tier2` spend on §25.2's stream exactly as a scored run's
        # are — the same activity, recorded through the same in-application path, because a
        # validation is the judge being run and not a different kind of call.
        #
        # In a `finally` because the provider bills for what it already answered. A run
        # abandoned part-way has spent money, and leaving that out of the ledger would make
        # the register understate the activity by however much a failed run cost.
        spend = await record_tier2_spend(settings, client.usage)

    target = _validation_dir(directory)
    (target / JUDGE_SCORES).write_text(
        json.dumps(
            {
                "judge_model": settings.inference_model,
                "embedding_model": settings.embedding_model,
                "metrics": sorted(metrics),
                "samples": [sample.pair_id for sample in drawn],
                "grounded_available": len(samples),
                "arabic_rows": len(every),
                "usage": client.usage.as_json(),
                "spend": spend,
                "scores": scores,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    # The sheet deliberately carries no judge score. An evaluator who could see them would
    # be anchoring on them, and the agreement would measure suggestibility.
    (target / EVALUATOR_SHEET).write_text(
        json.dumps(
            {
                "metrics": sorted(metrics),
                "samples": [
                    {
                        "pair_id": sample.pair_id,
                        "question": sample.question,
                        "answer": sample.answer,
                        "retrieved_contexts": list(sample.retrieved_contexts),
                        "reference": sample.reference,
                    }
                    for sample in drawn
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return EXIT_OK, {
        "judge_model": settings.inference_model,
        "sampled": len(drawn),
        "grounded_available": len(samples),
        "arabic_rows": len(every),
        "ungrounded_excluded": len(every) - len(samples),
        "judgments": len(scores),
        "wrote": [str(target / JUDGE_SCORES), str(target / EVALUATOR_SHEET)],
        "usage": client.usage.as_json(),
        "spend": spend,
    }


def _spearman(left: list[float], right: list[float]) -> float | None:
    """Rank correlation, ties averaged. `None` where either side is constant."""
    if len(left) < 2:
        return None

    def ranks(values: list[float]) -> list[float]:
        order = sorted(range(len(values)), key=lambda index: values[index])
        result = [0.0] * len(values)
        position = 0
        while position < len(order):
            end = position
            while end + 1 < len(order) and values[order[end + 1]] == values[order[position]]:
                end += 1
            shared = (position + end) / 2 + 1
            for index in range(position, end + 1):
                result[order[index]] = shared
            position = end + 1
        return result

    left_ranks, right_ranks = ranks(left), ranks(right)
    if len(set(left_ranks)) < 2 or len(set(right_ranks)) < 2:
        return None
    return statistics.correlation(left_ranks, right_ranks)


def _concentration(values: list[float]) -> float:
    """The share of judgments sitting on the most common value."""
    if not values:
        return 1.0
    counts = collections.Counter(values)
    return counts.most_common(1)[0][1] / len(values)


def compare(
    judge_scores: list[dict[str, Any]], evaluator_scores: list[dict[str, Any]]
) -> dict[str, Any]:
    """The agreement statistic and every diagnostic beside it."""

    def keyed(rows: list[dict[str, Any]]) -> dict[tuple[str, str], float]:
        return {(str(row["pair_id"]), str(row["metric"])): float(row["value"]) for row in rows}

    judged, rated = keyed(judge_scores), keyed(evaluator_scores)
    shared = sorted(set(judged) & set(rated))

    per_metric: dict[str, dict[str, Any]] = {}
    matches = 0
    for key in shared:
        entry = per_metric.setdefault(
            key[1], {"judgments": 0, "matches": 0, "judge": [], "evaluator": []}
        )
        entry["judgments"] += 1
        entry["judge"].append(judged[key])
        entry["evaluator"].append(rated[key])
        if band(judged[key]) == band(rated[key]):
            entry["matches"] += 1
            matches += 1

    breakdown: dict[str, Any] = {}
    for metric, entry in sorted(per_metric.items()):
        left, right = entry["judge"], entry["evaluator"]
        breakdown[metric] = {
            "judgments": entry["judgments"],
            "agreement": round(entry["matches"] / entry["judgments"], 4),
            "spearman": (lambda value: None if value is None else round(value, 4))(
                _spearman(left, right)
            ),
            "mean_absolute_difference": round(
                statistics.fmean(abs(a - b) for a, b in zip(left, right, strict=True)), 4
            ),
            "judge_mean": round(statistics.fmean(left), 4),
            "evaluator_mean": round(statistics.fmean(right), 4),
            "judge_concentration": round(_concentration(left), 4),
            "evaluator_concentration": round(_concentration(right), 4),
            "degenerate": max(_concentration(left), _concentration(right)) >= CONCENTRATION_CEILING,
        }

    return {
        "judgments": len(shared),
        "matches": matches,
        "agreement": round(matches / len(shared), 4) if shared else None,
        "per_metric": breakdown,
        "judge_only": sorted(f"{p}:{m}" for p, m in set(judged) - set(rated)),
        "evaluator_only": sorted(f"{p}:{m}" for p, m in set(rated) - set(judged)),
    }


def agree(directory: Path, *, write: bool) -> tuple[int, dict[str, Any]]:
    """Compare the two sides, record the evidence, and write the gate file if it holds."""
    target = _validation_dir(directory)
    judge_path, evaluator_path = target / JUDGE_SCORES, target / EVALUATOR_SCORES
    if not judge_path.exists():
        return EXIT_UNRUNNABLE, {"error": f"No {JUDGE_SCORES}. Run `emit` first."}
    if not evaluator_path.exists():
        return EXIT_UNRUNNABLE, {
            "error": f"No {EVALUATOR_SCORES} in {target}. The evaluator has not scored the sheet."
        }

    judge_blob = json.loads(judge_path.read_text(encoding="utf-8"))
    evaluator_blob = json.loads(evaluator_path.read_text(encoding="utf-8"))
    result = compare(judge_blob["scores"], evaluator_blob["scores"])
    rate = result["agreement"]
    if rate is None:
        return EXIT_UNRUNNABLE, {"error": "No judgment was scored by both sides."}

    evidence = {
        "statistic": "three-band judgment agreement",
        "bands": [0.0, BANDS[0], BANDS[1], 1.0],
        "minimum_agreement": tier2.MINIMUM_AGREEMENT,
        "judge_model": judge_blob.get("judge_model"),
        "embedding_model": judge_blob.get("embedding_model"),
        "evaluator": evaluator_blob.get("evaluator"),
        **result,
    }
    (target / AGREEMENT_EVIDENCE).write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    meets = rate >= tier2.MINIMUM_AGREEMENT
    if meets and write:
        # Extra keys beside `agreement` are deliberate: `tier2.read_agreement` reads only
        # that mapping, so the provenance travels with the rate rather than living in a
        # commit message. A reader must be able to see *who* scored the second side.
        (directory / tier2.AGREEMENT_FILE).write_text(
            json.dumps(
                {
                    "agreement": {gold_set.ARABIC: rate},
                    # Published beside the headline rather than left in the evidence file.
                    # `read_agreement` ignores these keys, but a reader must not have to go
                    # looking to discover that one metric carried far less of the rate than
                    # the others — a headline that hides a weak metric is the thing this
                    # whole validation exists to prevent.
                    "per_metric_agreement": {
                        metric: entry["agreement"]
                        for metric, entry in sorted(result["per_metric"].items())
                    },
                    "below_floor_metrics": sorted(
                        metric
                        for metric, entry in result["per_metric"].items()
                        if entry["agreement"] < tier2.MINIMUM_AGREEMENT
                    ),
                    "measured_at": evaluator_blob.get("scored_at"),
                    "judge_model": judge_blob.get("judge_model"),
                    "embedding_model": judge_blob.get("embedding_model"),
                    "evaluator": evaluator_blob.get("evaluator"),
                    "statistic": "three-band judgment agreement",
                    "judgments": result["judgments"],
                    "samples": len(judge_blob.get("samples", [])),
                    "evidence": f"{VALIDATION_DIR}/{AGREEMENT_EVIDENCE}",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    return (EXIT_OK if meets else EXIT_BELOW_FLOOR), {
        **evidence,
        "meets_floor": meets,
        "wrote_gate_file": bool(meets and write),
    }


def population_floor(means: dict[str, float]) -> float:
    """`tier2_answer_relevancy`: `POPULATION_MARGIN` beneath the worse language, to the cent
    beneath it rather than above, so the floor never sits nearer the mean than the margin."""
    return math.floor((min(means.values()) - POPULATION_MARGIN) * 100 + 1e-9) / 100


def population_file(directory: Path, embedding_model: str) -> Path:
    """Where one embedding model's population lives, beside the ones before it."""
    slug = embedding_model.replace("/", "--")
    return directory / VALIDATION_DIR / RELEVANCY_DIR / f"population-{slug}.json"


async def population(directory: Path) -> tuple[int, dict[str, Any]]:
    """`answer_relevancy` over every answer in both languages: the population
    `tier2_answer_relevancy` is derived from, measured with the configured judge.

    Every answer rather than the grounded ones, because relevancy needs no retrieved context.
    The floor is reported, not written: `manifest.json` moves in a change that says why.
    """
    samples = load_samples(directory, grounded_only=False, language=None)
    if not samples:
        return EXIT_UNRUNNABLE, {"error": "No answers.jsonl. Run `python -m tools.gold_answers`."}
    settings = load_settings(Environment.LOCAL)
    if (
        settings.inference_base_url is None
        or settings.inference_model is None
        or not settings.inference_api_key
    ):
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}
    if settings.embedding_model is None:
        return EXIT_UNRUNNABLE, {"error": "EMBEDDING_MODEL is not set; relevancy needs one."}

    client = tier2.MeasuredClient(clients.model(settings))
    metric = tier2.build_judge(
        client=client.client,
        model=settings.inference_model,
        embedding_model=settings.embedding_model,
    )[tier2.ANSWER_RELEVANCY]
    scores: list[dict[str, Any]] = []
    spend: dict[str, object] = {}
    try:
        for sample in samples:
            value = await tier2.score_one(tier2.ANSWER_RELEVANCY, metric, sample)
            if value is not None:
                scores.append(
                    {"pair_id": sample.pair_id, "language": sample.language, "value": value}
                )
    finally:
        # The same activity, through the same path, as `emit` — see there.
        spend = await record_tier2_spend(settings, client.usage)

    by_language: dict[str, list[float]] = collections.defaultdict(list)
    for score in scores:
        by_language[score["language"]].append(score["value"])
    means = {
        language: round(statistics.fmean(values), 4)
        for language, values in sorted(by_language.items())
    }
    if set(means) != {gold_set.ARABIC, gold_set.ENGLISH}:
        return EXIT_UNRUNNABLE, {"error": "Both languages must be scored.", "means": means}
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    payload: dict[str, Any] = {
        "what": (
            "answer_relevancy over every answer in both languages, measured with the "
            "calibrated metric: the basis for tier2_answer_relevancy in manifest.json."
        ),
        "measured_on": datetime.now(UTC).date().isoformat(),
        "means": means,
        "scored": {language: len(values) for language, values in sorted(by_language.items())},
        "answers": len(samples),
        "derived_floor": population_floor(means),
        "previous_floor": manifest.get("thresholds", {}).get("tier2_answer_relevancy"),
        "judge_model": settings.inference_model,
        "embedding_model": settings.embedding_model,
        "usage": client.usage.as_json(),
        "spend": spend,
        "scores": scores,
        "derived_for": manifest.get("version"),
    }
    path = population_file(directory, settings.embedding_model)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return EXIT_OK, {key: value for key, value in payload.items() if key != "scores"}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="judge_validation", description="§32.45's Arabic judge validation."
    )
    parser.add_argument("command", choices=("emit", "agree", "population"))
    parser.add_argument("--gold", type=Path, default=None)
    parser.add_argument("--size", type=int, default=DEFAULT_SAMPLE)
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Compute and record the agreement without writing judge_agreement.json.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)
    if arguments.command == "emit":
        status, payload = asyncio.run(emit(directory, size=arguments.size))
    elif arguments.command == "population":
        status, payload = asyncio.run(population(directory))
    else:
        status, payload = agree(directory, write=not arguments.no_write)
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
