"""Re-derive §18's credit model from measured production traffic (§18.1, §18.3, §25.2).

```
uv run --env-file .env python -m tools.economics_calibration measure
uv run          python -m tools.economics_calibration derive
```

**What this replaces.** §18.3's weights and `credit_cost_usd` were built on one assumed
token shape — 800 input, 700 output, labelled ASSUMED in `EULEN_UNIT_ECONOMICS.md` §1.2
because no Eulen traffic existed when they were written. `eval/thinking/` produced 756
settled turns through the real turn path, and this tool turns that, plus a measurement of
the auxiliary work the ledger row cannot see, into the weights the product charges.

**Why the thinking sweep alone is not enough, and what `measure` adds.** A `credit_ledger`
row sums the calls that settled *inside* the turn's reservation — the generation and the
router. The memory-lifecycle judge runs asynchronously **after** the turn settles (§11.3),
so it reaches §25.2's per-call stream and never the ledger row; title generation runs
there too. Deriving `w_aux` from the sweep's rows alone would therefore measure a
coefficient biased low by exactly the calls `w_aux` exists to pay for. `measure` re-runs
the same corpus threads with §25.2's stream collected in process and the post-turn jobs
driven the way `worker.py` drives them, which is the only place the full per-purpose split
exists.

**Why it runs at all three charged dial positions rather than one.** The auxiliary
purposes run on the internal rung whatever the student chose (§9.5's `UNREASONED_PURPOSES`),
so their *effort* does not vary with the dial — but their *input* carries the conversation,
and a higher dial writes longer answers for the next router call to read. The sweep's
synchronous portion puts that residual at about 12% of the auxiliary mean (Kruskal-Wallis
across seven arms, p = 0.39 unstratified) against a generation call that varies 4.5-fold,
so the additive form §18.3 requires holds — but "holds to within 12%" is a measurement,
and it is made here rather than assumed.

**What `derive` does not do.** It writes no settings. It reports the weights the evidence
supports, the safety margin the observed dispersion justifies, and what each would do to
every tier's window, and stops there — §18.1's capacities are founder-decided and
re-pegging the credit unit changes what every one of them buys.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import AUXILIARY_PURPOSES, baseline_cost
from eulen.accounts.models import DEFAULT_REASONING_TEMPERATURE, ReasoningTemperature, User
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
from tools.aux_overhead import COLLECTOR_TOKEN, Collector
from tools.scratch import ScratchDatabase
from tools.spend import rates_from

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
"""The three positions a student can actually select, and the three §18.3 charges for.

The internal rung is deliberately absent: it is not a dial position, nothing is charged at
it, and its cost reaches the model as part of `w_aux` rather than as a weight of its own.
"""

DEFAULT_SEED: Final = 20260921
DEFAULT_CONCURRENCY: Final = 4

AUXILIARY: Final = frozenset(purpose.value for purpose in AUXILIARY_PURPOSES)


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
                    gold = gold_set.load(REPOSITORY_ROOT / "eval" / "gold" / "v1")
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
        "model": settings.inference_model,
        "rates_per_million": {
            "input": str(settings.inference_input_price_per_million),
            "cached_input": str(settings.inference_cached_input_price_per_million),
            "output": str(settings.inference_output_price_per_million),
        },
        "failures": failures,
    }
    return (EXIT_INCOMPLETE if failures else EXIT_OK), payload


# ---------------------------------------------------------------- deriving ---


ARM_FOR_DIAL: Final[dict[str, str]] = {"low": "medium", "medium": "high", "high": "max"}
"""Which `eval/thinking/` arm is which dial position, through `LADDER` (§9.5, §32.34).

Every rung sits one wire state above its namesake, so the sweep's `medium` arm *is* a
student's Low, its `high` arm is Medium and its `max` arm is High. The sweep's other four
arms are wire states the product never sends, and no weight is derived from them.
"""

BOOTSTRAP_DRAWS: Final = 20000
CONFIDENCE: Final = 0.95

CAPACITY_SETTINGS: Final[tuple[str, ...]] = (
    "credits_idle_5h",
    "credits_idle_5d",
    "credits_mach_5h",
    "credits_mach_5d",
    "credits_escape_5h",
    "credits_escape_5d",
)
"""§18.1's general-pool capacities, named so the rescaling reads them rather than restating
them. Nothing here carries a copy of a configured number: `derive` compares what is
configured against what was measured, which only means something if it reads the one the
application reads."""

DEFAULT_DIAL: Final = DEFAULT_REASONING_TEMPERATURE.value
"""The dial every window is sized against, taken from the product rather than assumed."""


def now() -> datetime:
    """The clock a derivation is dated by — one seam, so a reproduction can hold it still."""
    return datetime.now(UTC)


def _quantiles(values: Sequence[float]) -> dict[str, float]:
    ordered = sorted(values)

    def at(fraction: float) -> float:
        return ordered[min(len(ordered) - 1, int(fraction * (len(ordered) - 1)))]

    return {"p05": at(0.05), "p50": at(0.50), "p95": at(0.95), "max": ordered[-1]}


def _interval(values: Sequence[float], *, seed: int = 11) -> tuple[float, float]:
    """A percentile bootstrap interval for the mean."""
    rng = random.Random(seed)
    size = len(values)
    means = sorted(
        statistics.mean([values[rng.randrange(size)] for _ in range(size)])
        for _ in range(BOOTSTRAP_DRAWS)
    )
    tail = (1.0 - CONFIDENCE) / 2.0
    return means[int(tail * BOOTSTRAP_DRAWS)], means[int((1.0 - tail) * BOOTSTRAP_DRAWS)]


def _window_margin(values: Sequence[float], turns: int, *, seed: int = 11) -> float:
    """The factor a window's budget needs for its real cost to fit, with 95% confidence.

    **Two risks composed in one procedure rather than added as two guesses.** The outer
    resample is estimation uncertainty — these are a few hundred turns, and the true mean
    is not exactly their mean. The inner draw is realisation: even a known mean does not
    say what one window of `turns` turns will actually cost. Drawing the second from the
    first is what makes the result cover both at once, and it is why this is a computation
    rather than a percentage somebody chose.

    It falls as `turns` rises, which is the honest shape — a window holding many turns is
    an average, and averages concentrate. It is therefore taken at the **tightest** window
    any tier has, so the same number covers every other tier with room to spare.
    """
    rng = random.Random(seed)
    size = len(values)
    point = statistics.mean(values)
    outcomes: list[float] = []
    for _ in range(BOOTSTRAP_DRAWS):
        resampled = [values[rng.randrange(size)] for _ in range(size)]
        outcomes.append(sum(resampled[rng.randrange(size)] for _ in range(turns)) / turns)
    outcomes.sort()
    return outcomes[int(CONFIDENCE * BOOTSTRAP_DRAWS)] / point


def _summary(values: Sequence[float]) -> dict[str, Any]:
    low, high = _interval(values)
    return {
        "turns": len(values),
        "mean": statistics.mean(values),
        "ci95": [low, high],
        "sd": statistics.pstdev(values),
        **_quantiles(values),
    }


def _load(directory: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Every per-turn cost this calibration rests on, from both measurements.

    **Both are recomputed from token counts with one arithmetic**, rather than one being
    read from a recorded `real_cost_usd` and the other derived: the two agree exactly
    today, and a calibration whose foundation depended on which of two code paths wrote a
    figure would be one nobody could re-derive.

    The thinking sweep supplies chat-call cost and nothing else — its rows come from
    `credit_ledger`, which cannot see the auxiliary calls that settle after the turn. The
    calibration run supplies both, and is the only source for `w_aux`.
    """
    settings = load_settings(Environment.LOCAL)
    rates = {
        "input": Decimal(str(settings.inference_input_price_per_million)),
        "cached_input": Decimal(str(settings.inference_cached_input_price_per_million or 0.0)),
        "output": Decimal(str(settings.inference_output_price_per_million)),
    }
    million = Decimal(1_000_000)

    def cost(input_: int, cached: int, output: int) -> float:
        return float(
            Decimal(input_) / million * rates["input"]
            + Decimal(cached) / million * rates["cached_input"]
            + Decimal(output) / million * rates["output"]
        )

    chat: dict[str, list[float]] = defaultdict(list)
    chat_by_language: dict[tuple[str, str], list[float]] = defaultdict(list)
    dial_for_arm = {arm: dial for dial, arm in ARM_FOR_DIAL.items()}

    settled: dict[tuple[str, str, int], dict[str, Any]] = {}
    for split in ("primary", "holdout"):
        path = REPOSITORY_ROOT / "eval" / "thinking" / "runs" / f"{split}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            row = json.loads(line)
            if row.get("status") == "complete" and row.get("ledger_status") == "settled":
                settled[(row["split"], row["unit"], int(row["turn"]))] = row
    for row in settled.values():
        dial = dial_for_arm.get(row["arm"])
        if dial is None:
            continue
        amount = cost(
            row["generation_input_tokens"],
            row["generation_cached_input_tokens"],
            row["generation_output_tokens"],
        )
        chat[dial].append(amount)
        chat_by_language[(dial, row["language"])].append(amount)
    sweep_turns = sum(len(values) for values in chat.values())

    turns_path = directory / "turns.jsonl"
    calls_path = directory / "calls.jsonl"
    index = {
        json.loads(line)["reservation_id"]: json.loads(line)
        for line in turns_path.read_text(encoding="utf-8").splitlines()
        if line
    }
    auxiliary_purposes = frozenset(purpose.value for purpose in AUXILIARY_PURPOSES)
    per_turn: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    by_purpose: dict[str, list[float]] = defaultdict(list)
    for line in calls_path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        call = json.loads(line)
        reservation = call.get("reservation_id")
        if reservation not in index:
            continue
        amount = cost(call["input_tokens"], call["cached_input_tokens"], call["output_tokens"])
        bucket = "aux" if call["purpose"] in auxiliary_purposes else "chat"
        per_turn[reservation][bucket] += amount
        by_purpose[call["purpose"]].append(amount)

    auxiliary: list[float] = []
    auxiliary_by_language: dict[str, list[float]] = defaultdict(list)
    auxiliary_by_position: dict[int, list[float]] = defaultdict(list)
    complete: dict[str, list[float]] = defaultdict(list)
    complete_by_language: dict[tuple[str, str], list[float]] = defaultdict(list)
    for reservation, buckets in per_turn.items():
        turn = index[reservation]
        chat[turn["dial"]].append(buckets["chat"])
        chat_by_language[(turn["dial"], turn["language"])].append(buckets["chat"])
        auxiliary.append(buckets["aux"])
        auxiliary_by_language[turn["language"]].append(buckets["aux"])
        auxiliary_by_position[int(turn["turn"])].append(buckets["aux"])
        # The complete cost of one turn, chat and auxiliary paired on the same turn rather
        # than two means added. This is the distribution a window actually spends from, so
        # it is the one the safety margin is computed over -- adding the means would drop
        # the covariance between the two and understate the spread.
        whole = buckets["chat"] + buckets["aux"]
        complete[turn["dial"]].append(whole)
        complete_by_language[(turn["dial"], turn["language"])].append(whole)

    evidence = {
        "chat": chat,
        "chat_by_language": chat_by_language,
        "complete": complete,
        "complete_by_language": complete_by_language,
        "auxiliary": auxiliary,
        "auxiliary_by_language": auxiliary_by_language,
        "auxiliary_by_position": auxiliary_by_position,
        "by_purpose": by_purpose,
    }
    # The model the evidence was measured on, from the measurement's own record. Reading the
    # configured model instead stamped whatever the deriving process had configured as the
    # provenance of traffic another model may have produced; a calibration re-derived after
    # a model change would then claim the new model's name for the old model's costs.
    measured = directory / "measure.json"
    measured_model = (
        json.loads(measured.read_text(encoding="utf-8")).get("model") if measured.exists() else None
    )
    provenance = {
        "thinking_sweep_turns": sweep_turns,
        "calibration_turns": len(per_turn),
        "model": measured_model,
        "rates_per_million": {name: str(value) for name, value in rates.items()},
    }
    return evidence, provenance


def derive(directory: Path) -> tuple[int, dict[str, Any]]:
    """Turn the measurements into the weights, the coefficient and the margin (§18.3).

    Writes no settings. It reports what the evidence supports and what each figure would do
    to every tier's window, and stops there.
    """
    settings = load_settings(Environment.LOCAL)
    configured_weights = {
        "low": settings.credit_weight_low,
        "medium": settings.credit_weight_medium,
        "high": settings.credit_weight_high,
    }
    configured_auxiliary = settings.credit_weight_auxiliary
    configured_credit_cost = settings.credit_cost_usd
    capacities_now = {
        name.removeprefix("credits_"): float(getattr(settings, name)) for name in CAPACITY_SETTINGS
    }

    evidence, provenance = _load(directory)
    chat: dict[str, list[float]] = evidence["chat"]
    missing = [dial for dial in ARM_FOR_DIAL if not chat.get(dial)]
    if missing:
        return EXIT_UNRUNNABLE, {"error": f"no measured turns at dial(s): {missing}"}

    # What the credit is pegged to *today*, computed from the shape `accounts/ledger.py`
    # holds, so "the margin the configuration currently carries" is a derived number rather
    # than a remembered one.
    baseline_now = float(baseline_cost(rates_from(settings)))
    peg = statistics.mean(chat["low"])
    auxiliary: list[float] = evidence["auxiliary"]
    auxiliary_mean = statistics.mean(auxiliary)

    weights = {dial: statistics.mean(values) / peg for dial, values in chat.items()}
    w_aux = auxiliary_mean / peg

    # Anchor A, the founder decision of 2026-09-22: capacities are rescaled so a window
    # buys the number of turns it buys today. The turn count per window is therefore
    # unchanged, which is also what fixes the margin's `turns` -- it is today's count, not
    # a figure that moves with the new weights.
    current_charge = configured_weights[DEFAULT_DIAL] + configured_auxiliary
    new_charge = weights[DEFAULT_DIAL] + w_aux
    turns_per_window = {
        name: capacity / current_charge for name, capacity in capacities_now.items()
    }
    tightest = min(turns_per_window.values())

    # The margin is computed over the **complete** per-turn cost at the default dial, which
    # is what a window spends. `credit_cost_usd` multiplies a charge of `weight + w_aux`,
    # and that product is the complete cost by construction -- so a margin derived from the
    # chat call alone would be a margin on the wrong distribution.
    whole: dict[str, list[float]] = evidence["complete"]
    spent = whole.get(DEFAULT_DIAL) or whole.get("low") or chat["low"]
    realisation = _window_margin(spent, max(1, round(tightest)))
    # Language-blind charging, the founder decision of 2026-09-22: a turn costs the same
    # credits in either language, so the peg has to stand up to a population that is
    # entirely the dearer one rather than to the mix this corpus happens to have.
    #
    # **Pooled across all three dials rather than taken at the default one.** The per-dial
    # Arabic/English ratios are 1.32, 1.05 and 1.23 -- the middle cell is the outlier, and a
    # margin taken from it alone would be a margin set by which of three cells happened to
    # be quietest. The gap is a property of the tokenizer, not of the dial, so the estimate
    # that uses all the evidence is the right one; the dials are equally represented, so
    # pooling does not weight one cost level over another.
    whole_by_language: dict[tuple[str, str], list[float]] = evidence["complete_by_language"]
    pooled: dict[str, list[float]] = defaultdict(list)
    for (_, language), values in whole_by_language.items():
        pooled[language].extend(values)
    everything = [value for values in pooled.values() for value in values]
    languages = {language: statistics.mean(values) for language, values in pooled.items()}
    mix = max(languages.values()) / statistics.mean(everything) if languages and everything else 1.0
    margin = realisation * mix
    credit_cost_usd = peg * margin

    # The per-dial complete cost a window is sized against. Chat is pooled over both
    # measurements; the auxiliary mean is the calibration run's, and is added rather than
    # paired because the sweep's turns have no auxiliary figure of their own.
    complete_cost = {
        dial: statistics.mean(values) + auxiliary_mean for dial, values in chat.items()
    }
    capacities = {name: turns * new_charge for name, turns in turns_per_window.items()}
    solvency = {
        name: {
            "turns_per_window": turns_per_window[name],
            "credits_now": capacities_now[name],
            "credits_rescaled": capacities[name],
            "budget_usd": capacities[name] * credit_cost_usd,
            "measured_cogs_usd": turns_per_window[name] * complete_cost[DEFAULT_DIAL],
            "headroom": (capacities[name] * credit_cost_usd)
            / (turns_per_window[name] * complete_cost[DEFAULT_DIAL]),
            "budget_usd_before": capacities_now[name] * configured_credit_cost,
            "headroom_before": (capacities_now[name] * configured_credit_cost)
            / (turns_per_window[name] * complete_cost[DEFAULT_DIAL]),
        }
        for name in capacities_now
    }

    payload: dict[str, Any] = {
        "derived_on": now().date().isoformat(),
        "provenance": provenance,
        "chat_cost_by_dial": {dial: _summary(values) for dial, values in sorted(chat.items())},
        "chat_cost_by_dial_and_language": {
            f"{dial}:{language}": _summary(values)
            for (dial, language), values in sorted(evidence["chat_by_language"].items())
            if values
        },
        "auxiliary": {
            **_summary(auxiliary),
            "by_language": {
                language: _summary(values)
                for language, values in sorted(evidence["auxiliary_by_language"].items())
            },
            "by_turn_position": {
                str(position): _summary(values)
                for position, values in sorted(evidence["auxiliary_by_position"].items())
            },
            "by_purpose_mean": {
                purpose: statistics.mean(values)
                for purpose, values in sorted(evidence["by_purpose"].items())
            },
        },
        "peg_usd": peg,
        "weights": {dial: weights[dial] for dial in ("low", "medium", "high")},
        "weights_now": configured_weights,
        "w_aux": w_aux,
        "w_aux_now": configured_auxiliary,
        "margin": {
            "window_turns": round(tightest),
            "estimation_and_realisation": realisation,
            "language_mix": mix,
            "language_mix_means": languages,
            "total": margin,
            "total_now": configured_credit_cost / baseline_now if baseline_now else None,
        },
        "credit_cost_usd": credit_cost_usd,
        "credit_cost_usd_now": configured_credit_cost,
        "complete_turn_cost_usd": complete_cost,
        "complete_turn_cost_measured": {
            dial: _summary(values) for dial, values in sorted(whole.items())
        },
        "charge_credits": {dial: weights[dial] + w_aux for dial in ("low", "medium", "high")},
        "charge_credits_now": {
            dial: configured_weights[dial] + configured_auxiliary for dial in configured_weights
        },
        "capacities": solvency,
        # A window spent entirely at one dial, for each dial: what fraction of its budget
        # the real cost consumes. **These should be identical**, and their being identical
        # is the property that makes the weights correct rather than merely measured -- a
        # weight is the dial's cost over the peg, so the cost-to-budget ratio cancels the
        # dial out entirely and no mix of dials can be cheaper or dearer to serve than any
        # other. A row that drifted from the others would mean a weight had stopped
        # describing the cost it was derived from.
        "coverage_by_dial": {
            dial: complete_cost[dial] / ((weights[dial] + w_aux) * credit_cost_usd)
            for dial in ("low", "medium", "high")
        },
    }
    return EXIT_OK, payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="economics_calibration",
        description="Re-derive §18's credit weights from measured traffic.",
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

    derived = sub.add_parser("derive", help="Turn the measurements into weights and a margin.")
    derived.add_argument("--directory", type=Path, default=DIRECTORY)
    derived.add_argument("--out", type=Path, default=DIRECTORY / "calibration.json")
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
    code, payload = derive(arguments.directory)
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    # Written only when the derivation ran: `--out` defaults to the committed record, and
    # an unrunnable invocation must not overwrite that evidence with its error.
    if code == EXIT_OK:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(text + "\n", encoding="utf-8")
    print(text)  # noqa: T201
    return code


if __name__ == "__main__":
    sys.exit(main())
