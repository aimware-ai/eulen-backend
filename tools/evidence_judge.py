"""Whether recorded answers say what the passages they cite say — the run, and its validation
(§10.12, §10.13, §32.45).

```
uv run python -m tools.evidence_judge judge [--language en]   # score the recorded answers
uv run python -m tools.evidence_judge emit                    # the judges' Arabic sample
uv run python -m tools.evidence_judge agree                   # compare with a human rater
```

**`judge` runs both judgments of `evaluation.claims`** over `answers.jsonl` — citation alignment per
verified citation, claim support per answer — on the release cadence Tier 2 runs on, never per pull
request: they are judges, and §32.45's split is on determinism. It exits `1` when a judged language
breaches a floor in the gold manifest, has no floor, or scored too little of what it could judge;
its report keeps per-sample scores, so two runs compare pair by pair with
`retrieval_eval --compare`.

**Arabic is refused until a human has validated both judgments** (founder decision, 2026-12-12).
`emit` puts an evenly spaced sample of Arabic citations and answers to the judges and writes, beside
their verdicts, a sheet for the rater that carries none — a rater who can see the judge's answer
measures suggestibility. The rater returns `rater_verdicts.json`:

```
{"rater_kind": "human", "rater": "<who scored it>",
 "citations": {"<unit id>": "supported" | "unsupported" | "unknown"},
 "answers": {"<pair id>": <the share of the answer's claims fully supported by their own citation,
                          0 to 1>}}
```

`agree` compares the judges with it — alignment as the proportion of matching verdicts beside
Cohen's kappa, claim support by `judge_validation`'s three-band rule — and writes
`claims.AGREEMENT_FILE` only where the rater is human, both judgments reach
`tier2.MINIMUM_AGREEMENT`, and neither side is degenerate (`judge_validation.CONCENTRATION_CEILING`:
thirty-nine "supported" and one exception is not a scale). The evidence is written whatever the
outcome.

**Spend is §18.9 Group D, `activity = retrieval_eval_tier2`** (§32.72), recorded through
`retrieval_eval.record_tier2_spend` in a `finally`, as `judge_validation.emit` does: a judgment of
the recorded answers is the release-cadence judge being run, and a run abandoned part-way has
still been billed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from tools import clients
from tools.evaluation import claims, tier2
from tools.evaluation import gold as gold_set
from tools.judge_validation import CONCENTRATION_CEILING, VALIDATION_DIR, band, draw
from tools.retrieval_eval import (
    EXIT_BREACH,
    EXIT_OK,
    EXIT_UNRUNNABLE,
    REPOSITORY_ROOT,
    record_tier2_spend,
)

EVIDENCE_DIR: Final = "claims"
"""Under the gold set's `validation/`, beside the Tier-2 judge's own evidence."""

JUDGE_VERDICTS: Final = "judge_verdicts.json"
RATER_SHEET: Final = "rater_sheet.json"
RATER_VERDICTS: Final = "rater_verdicts.json"
AGREEMENT_EVIDENCE: Final = "agreement.json"

DEFAULT_CITATIONS: Final = 40
DEFAULT_ANSWERS: Final = 20
"""The validation sample: forty citations, as Tier 2's validation draws forty answers, and twenty
answers, because reading every claim of an answer against its passages is the rater's longest
task and twenty is what one sitting holds."""


def _samples(directory: Path) -> tuple[tier2.Sample, ...]:
    return tier2.read_samples(directory / tier2.ANSWERS_FILE)


async def _run(
    units: Sequence[claims.Unit], answers: Sequence[claims.Answer]
) -> tuple[int, dict[str, Any], tuple[claims.Judged, ...], tuple[claims.SupportJudged, ...], str]:
    """Put `units` and `answers` to the configured judge, recording what it spent regardless."""
    settings = load_settings(Environment.LOCAL)
    if (
        settings.inference_base_url is None
        or settings.inference_model is None
        or not settings.inference_api_key
    ):
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}, (), (), ""
    client = tier2.MeasuredClient(clients.model(settings))
    judges = claims.build_judges(client=client.client, model=settings.inference_model)
    try:
        judged = await claims.judge(units, judges)
        supported = await claims.judge_support(answers, judges)
    finally:
        spend = await record_tier2_spend(settings, client.usage)
    spent = {"usage": client.usage.as_json(), "spend": spend}
    return EXIT_OK, spent, judged, supported, settings.inference_model


async def run_judge(directory: Path, languages: tuple[str, ...]) -> tuple[int, dict[str, Any]]:
    """Run both judgments over the recorded answers in `languages`, gated on the manifest."""
    settings = load_settings(Environment.LOCAL)
    agreement = claims.require_validated(directory, languages, judge_model=settings.inference_model)
    gold = gold_set.load(directory)
    samples = tuple(sample for sample in _samples(directory) if sample.language in languages)
    status, spent, judged, supported, model = await _run(
        claims.units(samples), claims.answers(samples)
    )
    if status != EXIT_OK:
        return status, spent
    report = claims.Report(
        version=gold.manifest.version,
        judge_model=model,
        judged=judged,
        supported=supported,
        agreement=agreement,
    )
    breaches = report.failures(gold.manifest.thresholds)
    return (EXIT_BREACH if breaches else EXIT_OK), {
        **report.as_json(),
        **spent,
        "breaches": list(breaches),
    }


def _evidence(directory: Path) -> Path:
    path = directory / VALIDATION_DIR / EVIDENCE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


async def emit(directory: Path, *, citations: int, answers: int) -> tuple[int, dict[str, Any]]:
    """Judge an evenly spaced Arabic sample and write the rater's blind sheet.

    Deliberately does not call `require_validated`: a gate that blocked its own validation could
    never be opened (`judge_validation`'s reasoning, unchanged). Where a rater has already returned
    verdicts, exactly what they rated is judged again rather than drawn afresh, so a re-validation
    compares the same material.
    """
    arabic = tuple(s for s in _samples(directory) if s.language == gold_set.ARABIC)
    every_unit = claims.units(arabic)
    every_answer = claims.answers(arabic)
    target = _evidence(directory)
    rated_path = target / RATER_VERDICTS
    if rated_path.exists():
        rated = json.loads(rated_path.read_text(encoding="utf-8"))
        units = tuple(u for u in every_unit if u.id in rated["citations"])
        chosen = tuple(a for a in every_answer if a.pair_id in rated["answers"])
        missing = (set(rated["citations"]) - {u.id for u in units}) | (
            set(rated["answers"]) - {a.pair_id for a in chosen}
        )
        if missing:
            return EXIT_UNRUNNABLE, {
                "error": f"the rater scored material the answers no longer hold: {sorted(missing)}"
            }
    else:
        units = draw(every_unit, citations)
        chosen = draw(every_answer, answers)
    status, spent, judged, supported, model = await _run(units, chosen)
    if status != EXIT_OK:
        return status, spent
    (target / JUDGE_VERDICTS).write_text(
        json.dumps(
            {
                "judge_model": model,
                "judge_reasoning_effort": tier2.JUDGE_REASONING_EFFORT,
                "instruments": dict(claims.INSTRUMENTS),
                "trials": claims.TRIALS,
                "citations": {entry.unit.id: list(entry.verdicts) for entry in judged},
                "answers": {
                    entry.answer.pair_id: [
                        None if trial is None else list(trial) for trial in entry.trials
                    ]
                    for entry in supported
                },
                **spent,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (target / RATER_SHEET).write_text(
        json.dumps(
            {
                "instructions": {
                    claims.CITATION_ALIGNMENT: claims.ALIGNMENT_INSTRUCTION,
                    claims.CLAIM_SUPPORT: claims.CLAIM_SUPPORT_INSTRUCTION,
                },
                "citations": [
                    {"id": u.id, "claim": u.claim, "quote": u.quote, "passage": u.passage}
                    for u in units
                ],
                "answers": [
                    {"pair_id": a.pair_id, "answer": a.text, "cited_passages": list(a.cited)}
                    for a in chosen
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return EXIT_OK, {
        "judge_model": model,
        "citations": len(units),
        "answers": len(chosen),
        "available": {"citations": len(every_unit), "answers": len(every_answer)},
        "wrote": [str(target / JUDGE_VERDICTS), str(target / RATER_SHEET)],
        **spent,
    }


def _concentration(values: Sequence[object]) -> float:
    return max(Counter(values).values()) / len(values)


def agreement(judge: Mapping[str, str | None], rater: Mapping[str, str]) -> dict[str, Any]:
    """Citation alignment: the raters' agreement over the citations both gave a verdict on.

    The proportion of matching verdicts is what §32.45's floor is stated in; Cohen's kappa discounts
    the agreement two raters reach by chance from how often each says each verdict, and is reported
    so a high proportion carried by a skewed scale is visible.
    """
    pairs = [
        (given, rater[key])
        for key in sorted(judge.keys() & rater.keys())
        if (given := judge[key]) is not None
    ]
    count = len(pairs)
    if count == 0:
        return {"judgments": 0, "agreement": None, "kappa": None, "degenerate": True}
    left = Counter(given for given, _ in pairs)
    right = Counter(rated for _, rated in pairs)
    observed = sum(1 for given, rated in pairs if given == rated) / count
    expected = sum(left[label] * right[label] for label in left) / count**2
    concentration = {
        "judge": _concentration([g for g, _ in pairs]),
        "rater": _concentration([r for _, r in pairs]),
    }
    return {
        "judgments": count,
        "agreement": round(observed, 4),
        "kappa": None if expected == 1 else round((observed - expected) / (1 - expected), 4),
        "concentration": {side: round(value, 4) for side, value in concentration.items()},
        "degenerate": max(concentration.values()) > CONCENTRATION_CEILING,
        "judge_verdicts": dict(sorted(left.items())),
        "rater_verdicts": dict(sorted(right.items())),
    }


def banded_agreement(judge: Mapping[str, float], rater: Mapping[str, float]) -> dict[str, Any]:
    """Claim support: the share of answers both raters place in the same third of [0, 1].

    `judge_validation`'s statistic, for its reason: a proportion of matching judgments is the
    countable event a 0.70 floor can be stated in, and thirds are fixed by the scale itself.
    """
    common = sorted(judge.keys() & rater.keys())
    if not common:
        return {"judgments": 0, "agreement": None, "degenerate": True}
    judged = [band(judge[key]) for key in common]
    rated = [band(rater[key]) for key in common]
    concentration = {"judge": _concentration(judged), "rater": _concentration(rated)}
    matched = sum(1 for given, scored in zip(judged, rated, strict=True) if given == scored)
    return {
        "judgments": len(common),
        "agreement": round(matched / len(common), 4),
        "mean_absolute_difference": round(
            sum(abs(judge[key] - rater[key]) for key in common) / len(common), 4
        ),
        "concentration": {side: round(value, 4) for side, value in concentration.items()},
        "degenerate": max(concentration.values()) > CONCENTRATION_CEILING,
    }


def _judge_support_score(trials: Sequence[Sequence[str] | None]) -> float | None:
    shares = [
        sum(1 for given in trial if given == "supported") / len(trial) for trial in trials if trial
    ]
    return sum(shares) / len(shares) if shares else None


def agree(directory: Path) -> tuple[int, dict[str, Any]]:
    """Compare the judges with the human rater, and record an agreement that opens Arabic."""
    target = directory / VALIDATION_DIR / EVIDENCE_DIR
    judged_path, rated_path = target / JUDGE_VERDICTS, target / RATER_VERDICTS
    if not judged_path.exists() or not rated_path.exists():
        return EXIT_UNRUNNABLE, {
            "error": f"agree needs both {judged_path} (from emit) and {rated_path} (the rater's)"
        }
    judged = json.loads(judged_path.read_text(encoding="utf-8"))
    rated = json.loads(rated_path.read_text(encoding="utf-8"))
    if judged.get("instruments") != claims.INSTRUMENTS:
        return EXIT_UNRUNNABLE, {
            "error": "the judges' verdicts were given on other instruments; run emit again"
        }
    if judged.get("judge_reasoning_effort") != tier2.JUDGE_REASONING_EFFORT:
        return EXIT_UNRUNNABLE, {
            "error": "the judges' verdicts were given at another reasoning level; run emit again"
        }
    stale = sorted(k for k, v in rated["citations"].items() if v not in claims.VERDICTS)
    stale += sorted(
        k
        for k, v in rated["answers"].items()
        if not isinstance(v, int | float) or not math.isfinite(v) or not 0 <= v <= 1
    )
    if stale:
        return EXIT_UNRUNNABLE, {"error": f"the rater gave values that are not scores: {stale}"}
    alignment = agreement(
        {key: claims.majority(verdicts) for key, verdicts in judged["citations"].items()},
        rated["citations"],
    )
    support = banded_agreement(
        {
            key: score
            for key, trials in judged["answers"].items()
            if (score := _judge_support_score(trials)) is not None
        },
        {key: float(value) for key, value in rated["answers"].items()},
    )
    measured = {claims.CITATION_ALIGNMENT: alignment, claims.CLAIM_SUPPORT: support}
    human = rated.get("rater_kind") == claims.HUMAN
    passed = human and all(
        result["agreement"] is not None
        and result["agreement"] >= tier2.MINIMUM_AGREEMENT
        and not result["degenerate"]
        for result in measured.values()
    )
    record = {
        "agreement": (
            {gold_set.ARABIC: {name: result["agreement"] for name, result in measured.items()}}
            if passed
            else {}
        ),
        "judge_model": judged["judge_model"],
        "judge_reasoning_effort": judged["judge_reasoning_effort"],
        "instruments": dict(claims.INSTRUMENTS),
        "rater_kind": rated.get("rater_kind"),
        "rater": rated.get("rater"),
        "measurement": measured,
        **({} if human else {"refused": "the rater is not recorded as human"}),
    }
    text = json.dumps(record, ensure_ascii=False, indent=2)
    (target / AGREEMENT_EVIDENCE).write_text(text, encoding="utf-8")
    if passed:
        (directory / claims.AGREEMENT_FILE).write_text(text, encoding="utf-8")
    return (EXIT_OK if passed else EXIT_BREACH), record


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evidence_judge",
        description="Whether recorded answers say what the passages they cite say.",
    )
    parser.add_argument("command", choices=("judge", "emit", "agree"))
    parser.add_argument(
        "--gold",
        type=Path,
        default=None,
        help=f"The gold-set version directory. Defaults to eval/gold/{gold_set.CURRENT_VERSION}.",
    )
    parser.add_argument(
        "--language",
        action="append",
        choices=list(gold_set.LANGUAGES),
        help="Restrict `judge` to one language. Repeatable. Defaults to both.",
    )
    parser.add_argument("--citations", type=int, default=DEFAULT_CITATIONS)
    parser.add_argument("--answers", type=int, default=DEFAULT_ANSWERS)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one command and print its result as JSON, as `retrieval_eval` does."""
    arguments = _parser().parse_args(argv)
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)
    if not (directory / tier2.ANSWERS_FILE).exists():
        print(json.dumps({"error": f"No {tier2.ANSWERS_FILE} in {directory}."}))  # noqa: T201
        return EXIT_UNRUNNABLE
    try:
        if arguments.command == "judge":
            languages = tuple(arguments.language or gold_set.LANGUAGES)
            status, payload = asyncio.run(run_judge(directory, languages))
        elif arguments.command == "emit":
            status, payload = asyncio.run(
                emit(directory, citations=arguments.citations, answers=arguments.answers)
            )
        else:
            status, payload = agree(directory)
    except claims.ClaimsNotValidatedError as unvalidated:
        print(json.dumps({"error": str(unvalidated)}))  # noqa: T201
        return EXIT_UNRUNNABLE
    except (gold_set.GoldSetError, KeyError, TypeError, ValueError) as malformed:
        print(json.dumps({"error": f"the record could not be read: {malformed!r}"}))  # noqa: T201
        return EXIT_UNRUNNABLE
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201
    return status


if __name__ == "__main__":
    sys.exit(main())
