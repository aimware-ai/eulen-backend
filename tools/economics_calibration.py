"""Measure what a turn costs, and derive the hold calibration from it (§18.5, §25.2).

```
uv run --env-file .env python -m tools.economics_calibration measure
uv run          python -m tools.economics_calibration derive
```

**What a calibration is for.** A student is charged exactly what each call cost (§18.6);
what a turn *holds* before it starts is a prediction, sized to cover 95% of measured turns
(`eulen.accounts.pricing.holds`). The prediction comes from real turns, and this tool is where they
come from: `measure` puts the corpus threads through the shipping turn path at all three
dial positions, with §25.2's stream collected in process and the post-turn jobs driven the
way `worker.py` drives them; `derive` turns what it collected into the calibration record
the product ships (`eulen/accounts/pricing/calibration/<provider>/<tier>/<model>.json`).

**Why the stream and not the ledger.** A turn's memory judge and title run after it
settles (§11.3) and are charged against its retention, so only the per-call stream has a
turn's whole cost in one place — the answer, the router, and the work after it.

**Tokens, never dollars.** The record holds every measured turn's token triple; holds are
priced from it at the instant they are taken, so a price change needs no re-measurement and
a model change needs a new one. `derive` reproduces the shipped record byte for byte from
the committed evidence, which is what makes the record checkable rather than trusted.

**What `derive` does not do.** It sets nothing a student is charged. It writes the record
the holds read and a report of what those holds are at today's prices.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import POST_TURN_PURPOSES
from eulen.accounts.models import ReasoningTemperature, User
from eulen.accounts.pricing.catalog import ModelKey, default_catalog
from eulen.accounts.pricing.holds import (
    CALIBRATION_SCHEMA,
    HOLD_QUANTILE,
    HoldPolicy,
    calibration_path,
    parse_calibration,
    quantile,
)
from eulen.accounts.pricing.readiness import meter_for
from eulen.accounts.pricing.units import charge_credits, hold_credits
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.analytics.tinybird import build_cost_ledger_stream
from eulen.chat import jobs as chat_jobs
from eulen.chat import service as chat_service
from eulen.chat.models import Generation
from eulen.chat.runtime import build_chat_runtime
from eulen.chat.streaming import EventKind
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import RedisConnection
from eulen.inference.runtime import build_inference_runtime
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.evaluation import tier1
from eulen.knowledge.ingestion.runtime import build_ingestion_runtime
from eulen.knowledge.runtime import build_knowledge_runtime
from tools import thinking_effort
from tools.collector import COLLECTOR_TOKEN, Collector
from tools.scratch import ScratchDatabase

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "economics"

EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2

DIALS: Final[tuple[ReasoningTemperature, ...]] = (
    ReasoningTemperature.LOW,
    ReasoningTemperature.MEDIUM,
    ReasoningTemperature.HIGH,
)
"""The three positions a student can actually select, each of which holds its own amount.

The internal rung is deliberately absent: it is not a dial position, and its calls are part
of every turn's measured cost rather than a turn of their own.
"""

DEFAULT_SEED: Final = 20260921
DEFAULT_CONCURRENCY: Final = 4

POST_TURN: Final = frozenset(purpose.value for purpose in POST_TURN_PURPOSES)


@dataclass(frozen=True, slots=True)
class Unit:
    """One scenario, in one language, at one dial — one thread of dependent turns."""

    scenario_id: str
    language: str
    dial: ReasoningTemperature

    @property
    def key(self) -> str:
        return f"{self.scenario_id}|{self.language}|{self.dial.value}"


async def _run_unit(
    runtime: Any,
    database: Database,
    *,
    unit: Unit,
    scenario: dict[str, Any],
    user_id: uuid.UUID,
) -> tuple[list[dict[str, Any]], str | None]:
    """One thread's turns and the post-turn work each of them causes.

    The turns are driven through `prepare`/`run` — what `chat/router.py` calls — and then
    `extract_memory` and `generate_title` are invoked with the runtime `worker.py` hands
    them. `generate_title` guards on `thread.title_generated`, so calling it after every
    turn is what the router does rather than an approximation of it: the job itself
    decides that only the first turn pays for a title.
    """
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            return [], f"{unit.key}: the evaluation account is missing"
        thread = await chat_service.create_thread(session, user_id)
        subscription = await resolve_subscription(session, user_id)
        session.expunge(user)
        session.expunge(thread)
        session.expunge(subscription)

    index: list[dict[str, Any]] = []
    for turn in scenario["turns"]:
        async with database.session() as session:
            path = await chat_service.active_path(session, thread.id)
            parent = path[-1] if path else None
            if parent is not None:
                session.expunge(parent)

        prepared = await runtime.runner.prepare(
            user=user,
            thread=thread,
            content=turn[unit.language],
            university=scenario["university"],
            major=scenario["major"],
            parent=parent,
            idempotency_key=None,
        )
        async for event in runtime.runner.run(prepared, subscription):
            if event.kind is EventKind.ERROR:
                return index, f"{unit.key} turn {turn['n']}: {event.data.get('code', 'unknown')}"

        context = {chat_jobs.STATE_KEY: runtime}
        await chat_jobs.extract_memory(context, str(prepared.user_message_id))
        await chat_jobs.generate_title(context, str(prepared.thread.id))

        async with database.session() as session:
            generation = await session.get(Generation, prepared.generation_id)
            reservation_id = generation.reservation_id if generation is not None else None
        if reservation_id is None:
            return index, f"{unit.key} turn {turn['n']}: the turn settled without a reservation"

        index.append(
            {
                "reservation_id": str(reservation_id),
                "unit": unit.key,
                "scenario_id": unit.scenario_id,
                "family": scenario["family"],
                "split": scenario["split"],
                "language": unit.language,
                "dial": unit.dial.value,
                "turn": turn["n"],
                "thread_id": str(thread.id),
            }
        )
    return index, None


async def measure(
    *,
    dials: tuple[ReasoningTemperature, ...],
    languages: tuple[str, ...],
    scenario_filter: tuple[str, ...],
    split: str,
    seed: int,
    concurrency: int,
    limit: int | None,
    directory: Path = DIRECTORY,
) -> tuple[int, dict[str, Any]]:
    """Run the corpus and keep every model call §25.2's stream carries."""
    corpus = thinking_effort.load_corpus()
    # "all" is the calibration default rather than a split: the held-out/primary division
    # exists to keep a *selection* honest, and nothing is being selected here. Estimating a
    # weight is better served by every scenario the corpus has.
    scenarios = [s for s in corpus["scenarios"] if split == "all" or s["split"] == split]
    if scenario_filter:
        scenarios = [s for s in scenarios if s["id"] in scenario_filter]
    if not scenarios:
        return EXIT_UNRUNNABLE, {"error": f"no scenarios match split {split!r}"}

    base = load_settings(Environment.LOCAL)
    if base.inference_base_url is None or base.inference_model is None:
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}
    if base.database_url is None:
        return EXIT_UNRUNNABLE, {"error": "DATABASE_URL is not set, so there is nowhere to run."}

    units = [
        Unit(scenario_id=s["id"], language=language, dial=dial)
        for s in scenarios
        for language in languages
        for dial in dials
    ]
    random.Random(seed).shuffle(units)
    if limit is not None:
        units = units[:limit]

    by_id = {s["id"]: s for s in scenarios}
    scratch_database = ScratchDatabase(base.database_url, prefix="eulen_calibration")
    failures: list[str] = []
    index: list[dict[str, Any]] = []

    directory.mkdir(parents=True, exist_ok=True)
    with Collector() as collector:
        settings = base.model_copy(
            update={
                "database_url": scratch_database.url,
                "analytics_api_url": collector.url,
                "analytics_token": COLLECTOR_TOKEN,
            }
        )
        await scratch_database.create()
        try:
            database = Database(settings)
            redis = RedisConnection(settings)
            async with httpx2.AsyncClient() as http:
                metering = CreditService(
                    settings,
                    BucketEngine(redis),
                    build_cost_ledger_stream(settings, http),
                    database=database,
                    overage_purchasable=False,
                )
                inference = build_inference_runtime(settings, database, redis, metering)
                knowledge = build_knowledge_runtime(settings, database, redis, metering, http)
                runtime = build_chat_runtime(
                    settings,
                    database,
                    redis,
                    inference,
                    knowledge,
                    build_ingestion_runtime(settings, http),
                    ObjectStorage(settings),
                    None,
                    None,
                )
                try:
                    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
                    async with database.session() as session:
                        await tier1.load_corpus(session, gold)
                    # One account per (scope, language, dial): `dial` is part of the key
                    # because it is stored on the user, and a single account cannot sit at
                    # two positions of the dial at once.
                    students: dict[tuple[Any, ...], uuid.UUID] = {}
                    for dial in dials:
                        for scope, user_id in (
                            await thinking_effort._students(database, scenarios, dial=dial)
                        ).items():
                            students[(*scope, dial.value)] = user_id

                    queue: asyncio.Queue[Unit] = asyncio.Queue()
                    for unit in units:
                        queue.put_nowait(unit)
                    lock = asyncio.Lock()

                    async def worker(worker_index: int) -> None:
                        while True:
                            try:
                                unit = queue.get_nowait()
                            except asyncio.QueueEmpty:
                                return
                            scenario = by_id[unit.scenario_id]
                            key = (
                                scenario["university"],
                                scenario["major"],
                                unit.language,
                                unit.dial.value,
                            )
                            try:
                                rows, failure = await _run_unit(
                                    runtime,
                                    database,
                                    unit=unit,
                                    scenario=scenario,
                                    user_id=students[key],
                                )
                            except Exception as error:
                                failures.append(f"{unit.key}: {error!r}")
                                print(f"[{worker_index}] FAILED {unit.key}: {error!r}", flush=True)  # noqa: T201
                                continue
                            async with lock:
                                index.extend(rows)
                                if failure is not None:
                                    failures.append(failure)
                            print(  # noqa: T201
                                f"[{worker_index}] {unit.key} {len(rows)} turns "
                                f"({len(index)} indexed)",
                                flush=True,
                            )

                    await asyncio.gather(*(worker(i) for i in range(max(1, concurrency))))
                finally:
                    await database.dispose()
                    await redis.close()
        finally:
            await scratch_database.drop()
        rows = list(collector.rows)
        refused = collector.refused

    calls = directory / "calls.jsonl"
    with calls.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    index_path = directory / "turns.jsonl"
    with index_path.open("w", encoding="utf-8") as handle:
        for row in index:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    payload = {
        "wrote": [str(calls), str(index_path)],
        "split": split,
        "dials": [d.value for d in dials],
        "languages": list(languages),
        "scenarios": len(scenarios),
        "units": len(units),
        "turns_indexed": len(index),
        "calls_collected": len(rows),
        "calls_refused": refused,
        "seed": seed,
        "concurrency": concurrency,
        "provider": settings.inference_provider,
        "service_tier": settings.inference_service_tier,
        "model": settings.inference_model,
        "failures": failures,
    }
    return (EXIT_INCOMPLETE if failures else EXIT_OK), payload


# ---------------------------------------------------------------- deriving ---


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def calibration_record(directory: Path, key: ModelKey) -> dict[str, Any]:
    """The calibration record `directory`'s evidence supports, for `key`.

    Every turn in `turns.jsonl`, in its order: the sum of every call the turn caused — the
    answer, the router, the memory judge, the title — and, separately, the sum of the two
    that run after it, which its retention pays for. Dated by the last call measured, so
    the same evidence always yields the same record.
    """
    index = _lines(directory / "turns.jsonl")
    calls = _lines(directory / "calls.jsonl")
    whole: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    after: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for call in calls:
        reservation = call.get("reservation_id")
        if reservation is None:
            continue
        triple = (
            int(call["input_tokens"]),
            int(call["cached_input_tokens"]),
            int(call["output_tokens"]),
        )
        for bucket in (whole, after) if call["purpose"] in POST_TURN else (whole,):
            total = bucket[reservation]
            for position, value in enumerate(triple):
                total[position] += value
    turns: dict[str, list[list[int]]] = {dial.value: [] for dial in DIALS}
    post_turn: list[list[int]] = []
    for row in index:
        reservation = row["reservation_id"]
        if reservation not in whole:
            continue
        turns[row["dial"]].append(whole[reservation])
        post_turn.append(after[reservation])
    measured_on = (
        max(datetime.fromisoformat(call["occurred_at"]) for call in calls).astimezone(UTC)
        if calls
        else None
    )
    try:
        where = directory.resolve().relative_to(REPOSITORY_ROOT).as_posix()
    except ValueError:
        where = directory.resolve().as_posix()
    return {
        "schema": CALIBRATION_SCHEMA,
        "provider": key.provider,
        "model": key.model,
        "service_tier": key.service_tier,
        "measured_on": None if measured_on is None else measured_on.date().isoformat(),
        "evidence": f"{where}/calls.jsonl, {where}/turns.jsonl",
        "turns": turns,
        "post_turn": post_turn,
    }


def serialise(record: dict[str, Any]) -> str:
    """The record as it is committed — one form, so a re-derivation is a byte comparison."""
    return json.dumps(record, indent=1) + "\n"


def _measured_key(directory: Path) -> ModelKey | None:
    """The model the evidence was measured on, from the measurement's own record.

    Never the deriving process's configuration: a calibration re-derived after a model
    change would otherwise claim the new model's name for the old model's turns. Provider and
    tier fall back to the configured ones only for a measurement written before it recorded
    them.
    """
    measured = directory / "measure.json"
    if not measured.exists():
        return None
    document = json.loads(measured.read_text(encoding="utf-8"))
    model = document.get("model")
    if not isinstance(model, str) or not model:
        return None
    settings = load_settings(Environment.LOCAL)
    return ModelKey(
        provider=str(document.get("provider") or settings.inference_provider),
        model=model,
        service_tier=str(document.get("service_tier") or settings.inference_service_tier),
    )


def hold_report(record: dict[str, Any], at: datetime) -> dict[str, Any]:
    """What the record's holds are at the catalog prices in force at `at`.

    Per dial: the hold (the 95th-percentile turn, whole credits), the typical turn a
    student is told about (the median), and the costliest turn measured — which the hold
    does not cover and settlement debits (§18.6).
    """
    settings = load_settings(Environment.LOCAL)
    calibration = parse_calibration(record)
    price = meter_for(settings, default_catalog()).model_price(calibration.key.model, at)
    policy = HoldPolicy(settings)
    dials: dict[str, Any] = {}
    for dial in DIALS:
        costs = [shape.cost_usd(price) for shape in calibration.turns[dial]]
        hold = hold_credits(policy.turn_usd(price, dial, calibration))
        over = sum(1 for cost in costs if charge_credits(cost) > hold)
        dials[dial.value] = {
            "turns": len(costs),
            "hold_credits": str(hold),
            "typical_credits": str(charge_credits(quantile(costs, Decimal("0.5")))),
            "mean_credits": str(charge_credits(sum(costs, Decimal(0)) / len(costs))),
            "max_credits": str(charge_credits(max(costs))),
            "turns_over_hold": over,
            "unconditioned_hold_credits": str(hold_credits(policy.turn_usd(price, dial, None))),
        }
    post = [shape.cost_usd(price) for shape in calibration.post_turn]
    return {
        "priced_at": at.isoformat(),
        "price_version": price.version,
        "hold_quantile": str(HOLD_QUANTILE),
        "dials": dials,
        "retention_credits": str(hold_credits(policy.retention_usd(price, calibration))),
        "post_turn_max_credits": str(charge_credits(max(post))),
    }


def derive(directory: Path) -> tuple[int, dict[str, Any], str | None]:
    """The calibration record and its report, or why there is none."""
    key = _measured_key(directory)
    if key is None:
        return EXIT_UNRUNNABLE, {"error": f"{directory / 'measure.json'} names no model"}, None
    record = calibration_record(directory, key)
    missing = [dial for dial, values in record["turns"].items() if not values]
    if missing:
        return EXIT_UNRUNNABLE, {"error": f"no measured turns at dial(s): {missing}"}, None
    report = {
        "record": str(calibration_path(key).relative_to(REPOSITORY_ROOT).as_posix()),
        "measured_on": record["measured_on"],
        "turns_measured": sum(len(values) for values in record["turns"].values()),
        **hold_report(record, datetime.now(UTC)),
    }
    return EXIT_OK, report, serialise(record)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="economics_calibration",
        description="Measure what a turn costs, and derive the hold calibration from it.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("measure", help="Run the corpus and collect every model call.")
    run.add_argument("--split", default="all", choices=("all", "primary", "holdout"))
    run.add_argument(
        "--dial",
        action="append",
        choices=[d.value for d in DIALS],
        help="Run only this dial position. Repeatable.",
    )
    run.add_argument("--language", action="append", choices=("en", "ar"), help="Repeatable.")
    run.add_argument("--scenario", action="append", help="Repeatable.")
    run.add_argument("--seed", type=int, default=DEFAULT_SEED)
    run.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    run.add_argument("--limit", type=int, default=None)
    run.add_argument("--out", type=Path, default=None)

    derived = sub.add_parser(
        "derive", help="Write the calibration record the holds read, and report the holds."
    )
    derived.add_argument("--directory", type=Path, default=DIRECTORY)
    derived.add_argument(
        "--check",
        action="store_true",
        help="Write nothing; fail if the shipped record differs from what the evidence yields.",
    )
    run.add_argument(
        "--directory",
        type=Path,
        default=DIRECTORY,
        help="Where to write calls.jsonl and turns.jsonl. Defaults to eval/economics/. "
        "Point it outside the repository when the working tree is on a syncing filesystem: "
        "an untracked file there can be rewritten under a long run, and unlike a tracked "
        "one nothing would detect it.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "measure":
        dials = tuple(ReasoningTemperature(d) for d in arguments.dial) if arguments.dial else DIALS
        languages = tuple(arguments.language) if arguments.language else ("en", "ar")
        code, payload = asyncio.run(
            measure(
                dials=dials,
                languages=languages,
                scenario_filter=tuple(arguments.scenario or ()),
                split=arguments.split,
                seed=arguments.seed,
                concurrency=arguments.concurrency,
                limit=arguments.limit,
                directory=arguments.directory,
            )
        )
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        if arguments.out is not None:
            arguments.out.parent.mkdir(parents=True, exist_ok=True)
            arguments.out.write_text(text + "\n", encoding="utf-8")
        print(text)  # noqa: T201
        return code
    # The subparsers are required, so argparse admits only `measure` and `derive`.
    code, payload, record = derive(arguments.directory)
    if code == EXIT_OK and record is not None:
        target = REPOSITORY_ROOT / payload["record"]
        if arguments.check:
            current = target.read_text(encoding="utf-8") if target.exists() else None
            payload["matches_shipped_record"] = current == record
            if current != record:
                code = EXIT_INCOMPLETE
        else:
            # Written only when the derivation ran: an unrunnable invocation must not
            # overwrite the shipped record with nothing.
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(record, encoding="utf-8", newline="\n")
    print(json.dumps(payload, indent=2, ensure_ascii=False))  # noqa: T201
    return code


if __name__ == "__main__":
    sys.exit(main())
