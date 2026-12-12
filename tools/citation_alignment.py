"""Whether answers' citations support what they are cited for — the run, and its validation
(§10.12, §10.13, §32.45).

```
uv run python -m tools.citation_alignment judge [--language en]   # score the recorded answers
uv run python -m tools.citation_alignment emit                    # the judge's Arabic sample
uv run python -m tools.citation_alignment agree                   # compare, and write the file
```

**`judge` scores every verified citation in `answers.jsonl`** with `evaluation.claims`, on the
release cadence Tier 2 runs on, never per pull request — it is a judge, and §32.45's split is on
determinism. Its report keeps per-citation scores, so two runs compare pair by pair with
`retrieval_eval --compare`. It exits `0` whenever it measured: no floor has been decided, and an
exit code that failed on an undecided number would be deciding it.

**Arabic is refused until `emit` and `agree` have validated this judge on Arabic.** `emit` puts an
evenly spaced sample of Arabic citations to the judge and writes, beside its verdicts, a sheet for a
second rater that carries no verdict — a rater who can see the judge's answer measures
suggestibility. The rater returns `rater_verdicts.json` (`{"verdicts": {"<unit id>": "supported" |
"unsupported" | "unknown"}, "rater": "<who or what scored it>"}`); `agree` compares it with the
judge's majority verdicts and writes `claims.AGREEMENT_FILE` only where the agreement reaches
`tier2.MINIMUM_AGREEMENT` and neither side is degenerate (`judge_validation.CONCENTRATION_CEILING`
— thirty-nine "supported" and one exception is not a scale). Cohen's kappa is reported beside the
proportion, never thresholded: the floor is the one §32.45's validation already uses, and a second
threshold chosen now would be chosen after the fact.

**Spend is §18.9 Group D, `activity = retrieval_eval_tier2`** (§32.72), recorded through
`retrieval_eval.record_tier2_spend` in a `finally`, as `judge_validation.emit` does: a judgment of
the recorded answers is the release-cadence judge being run, and a run abandoned part-way has
still been billed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from tools import clients
from tools.evaluation import claims, tier2
from tools.evaluation import gold as gold_set
from tools.judge_validation import CONCENTRATION_CEILING, DEFAULT_SAMPLE, VALIDATION_DIR, draw
from tools.retrieval_eval import EXIT_OK, EXIT_UNRUNNABLE, REPOSITORY_ROOT, record_tier2_spend

EXIT_BELOW_FLOOR: Final = 1
"""`agree` measured an agreement too low, or too degenerate, to validate the judge."""

EVIDENCE_DIR: Final = "citation_alignment"
"""Under the gold set's `validation/`, beside the Tier-2 judge's own evidence."""

JUDGE_VERDICTS: Final = "judge_verdicts.json"
RATER_SHEET: Final = "rater_sheet.json"
RATER_VERDICTS: Final = "rater_verdicts.json"


def _evidence(directory: Path) -> Path:
    path = directory / VALIDATION_DIR / EVIDENCE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _units(directory: Path) -> tuple[claims.Unit, ...]:
    return claims.units(tier2.read_samples(directory / tier2.ANSWERS_FILE))


async def _judged(
    units: tuple[claims.Unit, ...],
) -> tuple[int, dict[str, Any], tuple[claims.Judged, ...], str]:
    """Put `units` to the configured judge, recording what it spent whatever happens."""
    settings = load_settings(Environment.LOCAL)
    if (
        settings.inference_base_url is None
        or settings.inference_model is None
        or not settings.inference_api_key
    ):
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}, (), ""
    client = tier2.MeasuredClient(clients.model(settings))
    alignment = claims.build_judge(client=client.client, model=settings.inference_model)
    try:
        judged = await claims.judge(units, alignment)
    finally:
        spend = await record_tier2_spend(settings, client.usage)
    return (
        EXIT_OK,
        {"usage": client.usage.as_json(), "spend": spend},
        judged,
        settings.inference_model,
    )


async def run_judge(directory: Path, languages: tuple[str, ...]) -> tuple[int, dict[str, Any]]:
    """Score every verified citation in the recorded answers, in `languages`."""
    settings = load_settings(Environment.LOCAL)
    agreement = claims.require_validated(directory, languages, judge_model=settings.inference_model)
    gold = gold_set.load(directory)
    units = tuple(unit for unit in _units(directory) if unit.language in languages)
    status, spent, judged, model = await _judged(units)
    if status != EXIT_OK:
        return status, spent
    report = claims.Report(
        version=gold.manifest.version, judge_model=model, judged=judged, agreement=agreement
    )
    return EXIT_OK, {**report.as_json(), **spent}


async def emit(directory: Path, *, size: int) -> tuple[int, dict[str, Any]]:
    """Judge an evenly spaced sample of Arabic citations and write the rater's blind sheet.

    Deliberately does not call `require_validated`: a gate that blocked its own validation could
    never be opened (`judge_validation`'s reasoning, unchanged). Where a rater has already
    returned verdicts, exactly those units are judged again rather than a fresh draw, so a
    re-validation compares the same citations.
    """
    arabic = tuple(unit for unit in _units(directory) if unit.language == gold_set.ARABIC)
    target = _evidence(directory)
    rated_path = target / RATER_VERDICTS
    if rated_path.exists():
        rated = set(json.loads(rated_path.read_text(encoding="utf-8"))["verdicts"])
        drawn = tuple(unit for unit in arabic if unit.id in rated)
        missing = rated - {unit.id for unit in drawn}
        if missing:
            return EXIT_UNRUNNABLE, {
                "error": f"the rater judged citations the answers no longer hold: {sorted(missing)}"
            }
    else:
        drawn = draw(arabic, size)
    status, spent, judged, model = await _judged(drawn)
    if status != EXIT_OK:
        return status, spent
    (target / JUDGE_VERDICTS).write_text(
        json.dumps(
            {
                "judge_model": model,
                "instrument": claims.INSTRUMENT,
                "trials": claims.TRIALS,
                "verdicts": {entry.unit.id: list(entry.verdicts) for entry in judged},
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
                "instruction": claims.ALIGNMENT_INSTRUCTION,
                "citations": [
                    {
                        "id": unit.id,
                        "claim": unit.claim,
                        "quote": unit.quote,
                        "passage": unit.passage,
                    }
                    for unit in drawn
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return EXIT_OK, {
        "judge_model": model,
        "sampled": len(drawn),
        "available": len(arabic),
        "wrote": [str(target / JUDGE_VERDICTS), str(target / RATER_SHEET)],
        **spent,
    }


def agreement(judge: Mapping[str, str | None], rater: Mapping[str, str]) -> dict[str, Any]:
    """The two raters' agreement over the citations both gave a verdict on.

    The proportion of matching verdicts is what §32.45's floor is stated in; Cohen's kappa
    discounts the agreement two raters reach by chance from how often each says each verdict, and
    is reported so a high proportion carried by a skewed scale is visible.
    """
    pairs = [
        (given, rater[key])
        for key in sorted(judge.keys() & rater.keys())
        if (given := judge[key]) is not None
    ]
    count = len(pairs)
    if count == 0:
        return {"citations": 0, "agreement": None, "kappa": None, "degenerate": True}
    left = Counter(given for given, _ in pairs)
    right = Counter(rated for _, rated in pairs)
    observed = sum(1 for given, rated in pairs if given == rated) / count
    expected = sum(left[label] * right[label] for label in left) / count**2
    concentration = {
        "judge": max(left.values()) / count,
        "rater": max(right.values()) / count,
    }
    return {
        "citations": count,
        "agreement": round(observed, 4),
        "kappa": None if expected == 1 else round((observed - expected) / (1 - expected), 4),
        "concentration": {side: round(value, 4) for side, value in concentration.items()},
        "degenerate": max(concentration.values()) > CONCENTRATION_CEILING,
        "judge_verdicts": dict(sorted(left.items())),
        "rater_verdicts": dict(sorted(right.items())),
    }


def agree(directory: Path) -> tuple[int, dict[str, Any]]:
    """Compare the judge's majority verdicts with the rater's, and record a passing agreement."""
    target = directory / VALIDATION_DIR / EVIDENCE_DIR
    judged_path, rated_path = target / JUDGE_VERDICTS, target / RATER_VERDICTS
    if not judged_path.exists() or not rated_path.exists():
        return EXIT_UNRUNNABLE, {
            "error": f"agree needs both {judged_path} (from emit) and {rated_path} (the rater's)"
        }
    judged = json.loads(judged_path.read_text(encoding="utf-8"))
    rated = json.loads(rated_path.read_text(encoding="utf-8"))
    if judged.get("instrument") != claims.INSTRUMENT:
        return EXIT_UNRUNNABLE, {
            "error": "the judge's verdicts were given on another instrument; run emit again"
        }
    stale = sorted(key for key, value in rated["verdicts"].items() if value not in claims.VERDICTS)
    if stale:
        return EXIT_UNRUNNABLE, {"error": f"the rater gave verdicts that are not verdicts: {stale}"}
    majorities = {key: claims.majority(verdicts) for key, verdicts in judged["verdicts"].items()}
    measured = agreement(majorities, rated["verdicts"])
    rate = measured["agreement"]
    passed = rate is not None and rate >= tier2.MINIMUM_AGREEMENT and not measured["degenerate"]
    record = {
        "agreement": {gold_set.ARABIC: rate} if passed else {},
        "judge_model": judged["judge_model"],
        "instrument": claims.INSTRUMENT,
        "rater": rated.get("rater"),
        "measurement": measured,
    }
    (target / "agreement.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if passed:
        (directory / claims.AGREEMENT_FILE).write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return (EXIT_OK if passed else EXIT_BELOW_FLOOR), record


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="citation_alignment",
        description="Whether recorded answers' citations support what they are cited for.",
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
    parser.add_argument("--size", type=int, default=DEFAULT_SAMPLE, help="`emit`'s sample size.")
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
            status, payload = asyncio.run(emit(directory, size=arguments.size))
        else:
            status, payload = agree(directory)
    except claims.AlignmentNotValidatedError as unvalidated:
        print(json.dumps({"error": str(unvalidated)}))  # noqa: T201
        return EXIT_UNRUNNABLE
    except (gold_set.GoldSetError, KeyError, TypeError, ValueError) as malformed:
        print(json.dumps({"error": f"the record could not be read: {malformed!r}"}))  # noqa: T201
        return EXIT_UNRUNNABLE
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201
    return status


if __name__ == "__main__":
    sys.exit(main())
