"""The retrieval evaluation harness's entry point (§10.13, §32.45, §29.2).

Two tiers behind one command, because they answer the same question at two costs:

```
uv run python -m tools.retrieval_eval --tier 1          # every merge, zero inference
uv run python -m tools.retrieval_eval --tier 2          # nightly and per release candidate
```

**Tier 1 gates merges and exits non-zero on a breach.** That is the whole point of it being
deterministic and free: a gate that costs money gets budgeted away and a gate that is
non-deterministic gets re-run until it passes. CI runs it in the test job, where Postgres is
already a real service (§29.3).

**It builds and drops its own database.** The corpus it scores against is the versioned gold
set, loaded through the same `corpus.add_chunk` the product writes with — a harness that
inserted rows directly would measure a corpus the product could never produce, and would do
it silently, because a null `tsvector` matches nothing rather than raising.

**Thresholds live with the gold set, not here** (`eval/gold/v1/manifest.json`). A floor is
only meaningful beside the pairs it was measured over, so lowering one is a visible edit to a
data file in a pull request rather than a constant somebody adjusted until the build went
green.

**Tier 2 refuses to score Arabic until the judge is validated** (§32.45). See
`eulen/knowledge/evaluation/tier2.py`: an unvalidated Arabic judge produces numbers that look
like evidence and are not, so the run errors rather than footnoting them.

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
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import httpx2
from sqlalchemy.ext.asyncio import create_async_engine

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import ModelCall, Purpose
from eulen.analytics.activity import Activity
from eulen.analytics.tinybird import build_cost_ledger_stream
from eulen.data.engine import Database, normalise_database_url
from eulen.data.redis import RedisConnection
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.evaluation import tier1, tier2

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


def _database_name() -> str:
    """A throwaway database for one run.

    A database of its own rather than the one `DATABASE_URL` names, for the reason the test
    suite's fixture gives: a harness run must never truncate a developer's working data, and
    building the schema from nothing on every run is what keeps `alembic upgrade` against an
    empty database a tested path rather than a remembered one.
    """
    return f"eulen_eval_{uuid.uuid4().hex}"


async def _run_tier1(directory: Path, database_url: str, k: int) -> tuple[int, dict[str, object]]:
    """Load the gold corpus into a scratch database and score it."""
    from alembic import command
    from alembic.config import Config as AlembicConfig
    from sqlalchemy import Connection, text

    gold = gold_set.load(directory)

    def upgrade(connection: Connection) -> None:
        config = AlembicConfig(str(REPOSITORY_ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    normalised, connect_args = normalise_database_url(database_url)
    name = _database_name()
    admin = create_async_engine(normalised, connect_args=connect_args, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        await admin.dispose()

    scratch_url = _with_database(normalised, name)
    try:
        engine = create_async_engine(scratch_url, connect_args=connect_args)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(upgrade)
        finally:
            await engine.dispose()

        settings = load_settings(Environment.TEST).model_copy(update={"database_url": scratch_url})
        database = Database(settings)
        try:
            async with database.session() as session:
                await tier1.load_corpus(session, gold)
            async with database.session() as session:
                report = await tier1.score(session, gold, k=k)
        finally:
            await database.dispose()
    finally:
        admin = create_async_engine(
            normalised, connect_args=connect_args, isolation_level="AUTOCOMMIT"
        )
        try:
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        finally:
            await admin.dispose()

    breaches = report.failures(gold.manifest.thresholds)
    payload: dict[str, object] = {
        "tier": 1,
        "counts": gold_set.counts(gold),
        **report.as_json(),
        "breaches": list(breaches),
    }
    return (EXIT_BREACH if breaches else EXIT_OK), payload


def _with_database(url: str, name: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{name}"))


async def _run_tier2(directory: Path, languages: tuple[str, ...]) -> tuple[int, dict[str, object]]:
    """Judge answered samples, refusing an unvalidated Arabic judge (§32.45).

    **The samples come from a file rather than being generated here**, and that is not a
    shortcut. Tier 2 judges *answers*, which means a generation pass has to have produced
    them — nightly, against a release candidate, through the real turn path. Generating them
    inside the harness would mean the judge scored a pipeline assembled for the occasion
    rather than the one that ships.
    """
    gold = gold_set.load(directory)
    agreement = tier2.require_validated_judge(directory, languages)

    samples_path = directory / "answers.jsonl"
    if not samples_path.exists():
        return EXIT_UNRUNNABLE, {
            "tier": 2,
            "error": (
                f"No answers.jsonl in {directory}. Tier 2 judges answers, so a generation "
                "pass has to produce them first — see the module docstring."
            ),
        }

    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        return EXIT_UNRUNNABLE, {
            "tier": 2,
            "error": "The inference provider is not configured, so there is no judge to run.",
        }

    from openai import AsyncOpenAI

    # Wrapped, because `ragas` drives the client itself and the only place the provider's
    # own `usage` block can be observed is between the SDK and the judge (§32.72).
    client = tier2.MeasuredClient(
        AsyncOpenAI(api_key=settings.inference_api_key or "", base_url=settings.inference_base_url)
    )
    metrics = tier2.build_judge(
        client=client.client,
        model=settings.inference_model,
        embedding_model=settings.embedding_model,
    )
    samples = tuple(
        tier2.Sample(
            pair_id=str(row["pair_id"]),
            language=str(row["language"]),
            question=str(row["question"]),
            answer=str(row["answer"]),
            retrieved_contexts=tuple(str(value) for value in row["retrieved_contexts"]),
            reference=str(row["reference"]),
        )
        for row in (
            json.loads(line)
            for line in samples_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
        if row["language"] in languages
    )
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

    The service is constructed with a bucket engine it never touches: `record_platform_call`
    moves no bucket by definition — there is no student — and handing it the real engine
    would only give it something it must not use.

    **Public because `tools/judge_validation.py` runs the same judge.** §32.45's validation
    drives `tier2.score_one` against the live provider over the same `MeasuredClient`, so its
    spend is the same activity's and has to reach the same row. A second copy of this would
    be a second place for the activity, the purpose or the pricing to drift.
    """
    async with httpx2.AsyncClient() as http:
        metering = CreditService(
            settings,
            BucketEngine(RedisConnection(settings)),
            build_cost_ledger_stream(settings, http),
            overage_purchasable=False,
        )
        call = ModelCall(
            purpose=Purpose.CHAT,
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            output_tokens=usage.output_tokens,
        )
        if usage.calls:
            await metering.record_platform_call(
                purpose=Purpose.CHAT,
                call=call,
                at=datetime.now(UTC),
                activity=Activity.RETRIEVAL_EVAL_TIER2,
            )
    return {"activity": Activity.RETRIEVAL_EVAL_TIER2.value, **usage.as_json()}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="retrieval_eval", description="§10.13's retrieval evaluation harness."
    )
    parser.add_argument("--tier", type=int, choices=(1, 2), default=1)
    parser.add_argument(
        "--gold",
        type=Path,
        default=None,
        help="The gold-set version directory. Defaults to eval/gold/v1.",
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
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)

    try:
        if arguments.tier == 1:
            # The set is loaded and validated **before** the database is looked for: a
            # malformed gold set is a broken gate whether or not Postgres is reachable, and
            # reporting the missing variable instead would send a reader looking for the
            # wrong problem.
            gold_set.load(directory)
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
    except gold_set.GoldSetError as invalid:
        print(json.dumps({"error": str(invalid)}))  # noqa: T201
        return EXIT_UNRUNNABLE
    except (
        tier2.ArabicJudgeUnvalidatedError,
        tier2.JudgeNotCalibratedError,
        tier2.MetricsUnavailableError,
    ) as unvalidated:
        print(json.dumps({"tier": 2, "error": str(unvalidated)}))  # noqa: T201
        return EXIT_UNRUNNABLE

    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201
    return status


if __name__ == "__main__":
    sys.exit(main())
