"""The retrieval evaluation harness's entry point (§10.13, §32.45, §29.2).

Two tiers behind one command, because they answer the same question at two costs:

```
uv run python -m tools.retrieval_eval --tier 1          # every merge, zero inference
uv run python -m tools.retrieval_eval --tier 2          # nightly and per release candidate
uv run python -m tools.retrieval_eval --compare BEFORE.json AFTER.json
```

**Tier 1 gates merges and exits non-zero on a breach.** That is the whole point of it being
deterministic and free: a gate that costs money gets budgeted away and a gate that is
non-deterministic gets re-run until it passes. CI runs it in the test job, where Postgres is
already a real service (§29.3).

**It builds and drops its own database.** The corpus it scores against is the versioned gold
set, loaded through the same `corpus.add_chunk` the product writes with — a harness that
inserted rows directly would measure a corpus the product could never produce, and would do
it silently, because a null `tsvector` matches nothing rather than raising.

**Thresholds live with the gold set, not here** (`eval/gold/v2/manifest.json`). A floor is
only meaningful beside the pairs it was measured over, so lowering one is a visible edit to a
data file in a pull request rather than a constant somebody adjusted until the build went
green.

**Tier 1 also audits the recorded answers' evidence, in code** (`evaluation/evidence.py`): every
citation in `answers.jsonl` is re-verified by §10.12's own `citations.verify` against the passages
the model read, and one that does not verify is a breach — the guarantee says it never reaches a
student. An answer given the gold passage that does not cite it is named, and a language whose
answers do so too often breaches the manifest's `evidence_reference_cited`.

**`--compare` puts two reports side by side, pair by pair** (`evaluation/statistics.py`): each
metric both scored, as the paired difference with its 95% interval. It reads two saved reports
and calls nothing.

**Tier 2 refuses to score Arabic until the judge is validated** (§32.45). See
`tools/evaluation/tier2.py`: an unvalidated Arabic judge produces numbers that look
like evidence and are not, so the run errors rather than footnoting them.

**Tier 2 gates on how much was scored as well as on what the scores say.** A mean over the
few samples a failing judge answered clears every floor, so the manifest's `tier2_min_coverage`
sets the smallest share of a metric's eligible samples that must be scored, per language and
per metric; a run below it exits `1` like any other breach. A turn that retrieved nothing is not
asked about on the context metrics, so their coverage cannot see it: `tier2_min_retrieval` sets
the smallest share of a language's samples that must have retrieved a passage at all.

**Tier 2's spend is §18.9 Group D, and it reaches §25.2's stream through the
*in-application* path** (§32.72). Unlike the offline scripts in `tools/spend.py`, Tier 2
drives the configured provider, so its cost is recorded through the same
`CreditService.record_platform_call` a citation regeneration or a readiness probe uses —
with `activity = retrieval_eval_tier2` set, and with the token counts the provider itself
reported rather than a count of calls multiplied by an assumption. `MeasuredClient` is what
makes the second half true.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.activity import Activity
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.ledger import ModelCall, Purpose
from eulen.chat.runtime import memory_lexing
from eulen.data.engine import Database
from tools import clients
from tools.evaluation import evidence, statistics, tier1, tier2
from tools.evaluation import gold as gold_set
from tools.evaluation import memory as memory_set
from tools.scratch import ScratchDatabase, harness_redis

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent

EXIT_OK: Final = 0
EXIT_BREACH: Final = 1
EXIT_UNRUNNABLE: Final = 2
"""Three outcomes, deliberately distinct.

A breach is a quality regression and a build that should fail; an unrunnable harness — no
database, a malformed set — is a *broken gate*, which is a different problem with a
different fix. Collapsing them would let a CI job that silently stopped measuring look
exactly like one that measured and passed.
"""


async def _run_tier1(directory: Path, database_url: str, k: int) -> tuple[int, dict[str, object]]:
    """Load the gold corpus into a scratch database and score it.

    A database of its own rather than the one `DATABASE_URL` names (`tools/scratch.py`): a
    harness run must never truncate a developer's working data.
    """
    gold = gold_set.load(directory)
    memory_gold = memory_set.load(memory_set.default_directory(REPOSITORY_ROOT))
    record = json.loads(MEMORY_RECORD.read_text(encoding="utf-8"))
    shipped = record["decisions"]["embedding"]["shipped"]
    vectors = memory_set.load_vectors(
        memory_set.vector_file(memory_gold_directory(), shipped["model"], shipped["variant"])
    )
    scratch_database = ScratchDatabase(database_url, prefix="eulen_eval")
    await scratch_database.create()
    try:
        settings = load_settings(Environment.TEST).model_copy(
            update={"database_url": scratch_database.url}
        )
        database = Database(settings)
        try:
            async with database.session() as session:
                await tier1.load_corpus(session, gold)
            async with database.session() as session:
                report = await tier1.score(session, gold, k=k)
            memory_report = await memory_set.score(
                database,
                memory_gold,
                vectors,
                model=shipped["model"],
                lexing=memory_lexing(settings),
            )
        finally:
            await database.dispose()
    finally:
        await scratch_database.drop()

    answers = directory / tier2.ANSWERS_FILE
    if not answers.exists():
        audit_breaches: tuple[str, ...] = (
            f"no {tier2.ANSWERS_FILE} in {directory}, so no recorded answer's evidence was audited",
        )
        audited: dict[str, Any] | None = None
    else:
        try:
            audit = evidence.audit(tier2.read_samples(answers))
        except (KeyError, TypeError, ValueError) as malformed:
            return EXIT_UNRUNNABLE, {
                "tier": 1,
                "error": f"{answers.name} could not be audited: {malformed!r}",
            }
        audit_breaches, audited = audit.failures(gold.manifest.thresholds), audit.as_json()
    breaches = (
        *report.failures(gold.manifest.thresholds),
        *memory_report.failures(memory_gold.thresholds()),
        *memory_disagreements(memory_report, record["production"]),
        *audit_breaches,
    )
    payload: dict[str, object] = {
        "tier": 1,
        "counts": gold_set.counts(gold),
        **report.as_json(),
        "memory": memory_report.as_json(),
        "evidence": audited,
        "breaches": list(breaches),
    }
    return (EXIT_BREACH if breaches else EXIT_OK), payload


MEMORY_RECORD: Final = REPOSITORY_ROOT / "eval" / "launch" / "memory_parameters.json"
"""B6's decision record, whose `production` block Tier 1 must reproduce through the product."""

MEMORY_TOLERANCE: Final = 0.005
"""How far a Tier-1 memory number may sit from the record's before they disagree.

Not zero, for one measured reason: the product multiplies a stored `float32` vector by the
query's `float64` values in NumPy's precision, and the record's replica in Python's, so a
cosine can differ in its eighth digit — enough to swap two facts whose scores tie to that
digit, and nothing else. A disagreement wider than this is a real one: the product no longer
ranks the way the decision says it does.
"""


def memory_gold_directory() -> Path:
    return memory_set.default_directory(REPOSITORY_ROOT)


def memory_disagreements(report: memory_set.Report, production: dict[str, Any]) -> tuple[str, ...]:
    """Where the product's memory layer departs from what B6 decided (§11.5).

    The decision record says which cap, ranking and comparison set ship and what each scores on
    the gold set; Tier 1 measures what the product actually does. A difference means the code or
    the configuration moved without the decision moving with it.
    """
    found: list[str] = []
    if report.k != production["k"]:
        found.append(f"memory cap {report.k} != decided {production['k']}")
    if report.comparison_limit != production["comparison_limit"]:
        found.append(
            f"comparison limit {report.comparison_limit} != decided "
            f"{production['comparison_limit']}"
        )
    for key, decided in sorted(production["cells"].items()):
        measured = report.cells.get(key)
        if measured is None:
            found.append(f"memory {key} was not measured")
            continue
        for metric in ("ndcg", "recall"):
            value = getattr(measured, metric)
            if abs(value - decided[metric]) > MEMORY_TOLERANCE:
                found.append(f"memory {key} {metric} {value:.4f} != decided {decided[metric]:.4f}")
    for key, decided_share in sorted(production["comparison"].items()):
        cases_share = report.comparison.get(key)
        if cases_share is None or abs(cases_share[1] - decided_share) > MEMORY_TOLERANCE:
            found.append(f"memory comparison {key} departs from the decided {decided_share:.4f}")
    return tuple(found)


async def _run_tier2(directory: Path, languages: tuple[str, ...]) -> tuple[int, dict[str, object]]:
    """Judge answered samples, refusing an unvalidated Arabic judge (§32.45).

    **The samples come from a file rather than being generated here**, and that is not a
    shortcut. Tier 2 judges *answers*, which means a generation pass has to have produced
    them — nightly, against a release candidate, through the real turn path. Generating them
    inside the harness would mean the judge scored a pipeline assembled for the occasion
    rather than the one that ships.
    """
    gold = gold_set.load(directory)
    settings = load_settings(Environment.LOCAL)
    try:
        agreement = tier2.require_validated_judge(
            directory,
            languages,
            judge_model=settings.inference_model,
        )
    except (AttributeError, TypeError, ValueError) as malformed:
        return EXIT_UNRUNNABLE, {
            "tier": 2,
            "error": f"{tier2.AGREEMENT_FILE} could not be read: {malformed!r}",
        }

    samples_path = directory / tier2.ANSWERS_FILE
    if not samples_path.exists():
        return EXIT_UNRUNNABLE, {
            "tier": 2,
            "error": (
                f"No answers.jsonl in {directory}. Tier 2 judges answers, so a generation "
                "pass has to produce them first — see the module docstring."
            ),
        }

    # A key is part of being configured: the SDK refuses to build a client without one,
    # which would otherwise surface as its traceback rather than this refusal.
    if (
        settings.inference_base_url is None
        or settings.inference_model is None
        or not settings.inference_api_key
    ):
        return EXIT_UNRUNNABLE, {
            "tier": 2,
            "error": "The inference provider is not configured, so there is no judge to run.",
        }

    # Wrapped, because `ragas` drives the client itself and the only place the provider's
    # own `usage` block can be observed is between the SDK and the judge (§32.72).
    client = tier2.MeasuredClient(clients.model(settings))
    metrics = tier2.build_judge(
        client=client.client,
        model=settings.inference_model,
    )
    # A file the gate cannot read is a broken gate, not a quality regression: an uncaught
    # exception exits `1`, which is `EXIT_BREACH`.
    try:
        samples = tuple(
            sample for sample in tier2.read_samples(samples_path) if sample.language in languages
        )
    except (KeyError, TypeError, ValueError) as malformed:
        return EXIT_UNRUNNABLE, {
            "tier": 2,
            "error": f"{samples_path.name} could not be read as answers: {malformed!r}",
        }
    report = await tier2.judge(
        samples,
        metrics=metrics,
        version=gold.manifest.version,
        judge_model=settings.inference_model,
        agreement=agreement,
    )
    spend = await record_tier2_spend(settings, client.usage)
    breaches = report.failures(gold.manifest.thresholds)
    payload: dict[str, object] = {
        "tier": 2,
        **report.as_json(),
        "spend": spend,
        "breaches": list(breaches),
    }
    return (EXIT_BREACH if breaches else EXIT_OK), payload


async def record_tier2_spend(settings: AppSettings, usage: tier2.JudgeUsage) -> dict[str, object]:
    """File the judge's measured tokens against `activity = retrieval_eval_tier2` (§32.72).

    **The in-application path, not the offline recorder.** §32.72 splits Group D by who
    makes the call: Tier 2 drives the configured provider, so it records through §25.2's
    existing platform-call path with an activity set. That path is `CreditService`'s, and
    building one here reaches it without a second copy of the pricing or the row shape.

    The service is constructed with a bucket engine and a database it never touches:
    `record_platform_call` moves no bucket and writes no ledger row by definition — there is
    no student — and handing it either would only give it something it must not use.

    **Public because `tools/judge_validation.py` runs the same judge.** §32.45's validation
    drives `tier2.score_one` against the live provider over the same `MeasuredClient`, so its
    spend is the same activity's and has to reach the same row. A second copy of this would
    be a second place for the activity, the purpose or the pricing to drift.
    """
    if settings.inference_model is None:
        raise ValueError("Tier 2's judge ran on no configured model, so nothing can price it.")
    database = Database(settings)
    try:
        async with clients.web() as http:
            metering = CreditService(
                settings,
                BucketEngine(harness_redis(settings)),
                build_cost_ledger_stream(settings, http),
                database=database,
                overage_purchasable=False,
            )
            now = datetime.now(UTC)
            call = ModelCall(
                purpose=Purpose.CHAT,
                model_requested=settings.inference_model,
                occurred_at=now,
                input_tokens=usage.input_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                output_tokens=usage.output_tokens,
            )
            if usage.calls:
                await metering.record_platform_call(
                    purpose=Purpose.CHAT,
                    call=call,
                    at=now,
                    activity=Activity.RETRIEVAL_EVAL_TIER2,
                )
    finally:
        await database.dispose()
    return {"activity": Activity.RETRIEVAL_EVAL_TIER2.value, **usage.as_json()}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="retrieval_eval", description="§10.13's retrieval evaluation harness."
    )
    parser.add_argument("--tier", type=int, choices=(1, 2), default=1)
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("BEFORE", "AFTER"),
        default=None,
        help="Compare two saved reports pair by pair instead of running a tier.",
    )
    parser.add_argument(
        "--gold",
        type=Path,
        default=None,
        help=f"The gold-set version directory. Defaults to eval/gold/{gold_set.CURRENT_VERSION}.",
    )
    parser.add_argument("--k", type=int, default=tier1.DEFAULT_K)
    parser.add_argument(
        "--language",
        action="append",
        choices=list(gold_set.LANGUAGES),
        help="Restrict a Tier-2 run to one language. Repeatable. Defaults to both.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one tier and print its report as JSON.

    JSON on stdout rather than a table, because the two readers are a person scanning a CI
    log and a job archiving a run — and a format that serves both is one that serves the
    second, since a person can read JSON and a script cannot read a table.
    """
    arguments = _parser().parse_args(argv)
    if arguments.compare is not None:
        try:
            before, after = (
                json.loads(path.read_text(encoding="utf-8")) for path in arguments.compare
            )
            compared = statistics.compare(before, after)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as unreadable:
            print(json.dumps({"error": f"the reports could not be compared: {unreadable!r}"}))  # noqa: T201
            return EXIT_UNRUNNABLE
        print(json.dumps({"compare": compared}, ensure_ascii=False, indent=2))  # noqa: T201
        return EXIT_OK
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)

    try:
        if arguments.tier == 1:
            # The set is loaded and validated **before** the database is looked for: a
            # malformed gold set is a broken gate whether or not Postgres is reachable, and
            # reporting the missing variable instead would send a reader looking for the
            # wrong problem.
            gold_set.load(directory)
            memory_set.load(memory_gold_directory())
            settings = load_settings(Environment.LOCAL)
            if settings.database_url is None:
                print(  # noqa: T201 — this is a CLI, and stdout is its output
                    json.dumps(
                        {
                            "tier": 1,
                            "error": (
                                "DATABASE_URL is not set, so there is nothing to score against."
                            ),
                        }
                    )
                )
                return EXIT_UNRUNNABLE
            status, payload = asyncio.run(_run_tier1(directory, settings.database_url, arguments.k))
        else:
            languages = tuple(arguments.language or gold_set.LANGUAGES)
            status, payload = asyncio.run(_run_tier2(directory, languages))
    except (gold_set.GoldSetError, memory_set.MemoryGoldError) as invalid:
        print(json.dumps({"error": str(invalid)}))  # noqa: T201
        return EXIT_UNRUNNABLE
    except (
        tier2.ArabicJudgeUnvalidatedError,
        tier2.JudgeConfigurationChangedError,
        tier2.JudgeNotCalibratedError,
    ) as unvalidated:
        print(json.dumps({"tier": 2, "error": str(unvalidated)}))  # noqa: T201
        return EXIT_UNRUNNABLE

    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201
    return status


if __name__ == "__main__":
    sys.exit(main())
