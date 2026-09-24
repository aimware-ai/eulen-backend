"""The reasoning-effort arm sweep: one wire effort per arm, everything else fixed (§9.5).

```
uv run --env-file .env python -m tools.thinking_effort --split primary
uv run --env-file .env python -m tools.thinking_effort --split holdout --arm high --arm max
```

**The question this answers.** `eulen/inference/reasoning.py`'s `LADDER` maps Eulen's four
rungs onto the route's wire vocabulary, and `DEFAULT_REASONING_TEMPERATURE` decides which
rung a student starts on. Nothing in this repository has ever measured what the levels are
worth. This harness runs the same conversations through the same production turn path at
every effort the route accepts, and `tools/thinking_judge.py` scores what comes back.
`eval/thinking/PREREGISTRATION.md` fixed the design before any arm was run.

**It drives the shipping turn path rather than reimplementing it**, exactly as
`tools/gold_answers.py` does. `TurnRunner.prepare` and `TurnRunner.run` are the same two
calls `chat/router.py` makes for a live request: the same classifier, the same descent
through §10.1.1's hierarchy, the same assembler, the same §10.12 citation enforcement, the
same metered reservation and settlement. One method is overridden — `TurnRunner.effort`,
which exists for this — and it is overridden to *pin* the effort rather than to change what
any other step does. That is the whole experimental manipulation.

**Arms are interleaved, not blocked.** Every (scenario, language, arm) unit goes into one
shuffled order under a recorded seed. A blocked design would confound the arm with the time
of day, with provider-side load, and with prefix-cache residency — all three of which move
over a run this long, and none of which is the variable under test.

**Conversations are multi-turn and each arm gets its own thread.** A scenario's three turns
are dependent: the second argues with the first, the third asks for something built on both.
The parent of each turn is resolved exactly as `chat/router.py` resolves it — the last
message on the active path — so region C is the production one. A thread per arm is what
keeps the arms independent; sharing one would put another arm's answers into this arm's
context.

**The retrieval corpus is `eval/gold/v1`**, loaded into the scratch database the same way
`tools/gold_answers.py` loads it. Four scenarios are written against documents that are
really in it, so §10.1.1's descent and §10.12's verification are genuinely on the path for
those turns rather than simulated. The gold set's Arabic documents are different papers
from its English ones, so an Arabic turn on a grounded scenario may legitimately ground on
nothing; the run records the grounding rate per language rather than assuming symmetry.

**A scratch database, dropped afterwards**, and **spend that is ordinary product spend**:
these are real turns by real accounts against real buckets, reserved and settled exactly as
a student's are. Both for the reasons `tools/gold_answers.py` gives.

**What is measured per turn** is written to `eval/thinking/runs/<split>.jsonl` as it is
produced — the run costs hours of real provider calls and a crash at turn 400 that
discarded 399 answers would be paid for twice.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import httpx2
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.metering import CreditLedgerEntry
from eulen.accounts.models import Language, ReasoningTemperature, User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.analytics.tinybird import build_cost_ledger_stream
from eulen.chat import service as chat_service
from eulen.chat.models import Generation
from eulen.chat.runtime import build_embedder
from eulen.chat.streaming import EventKind, GenerationStream
from eulen.chat.turn import Prepared, TurnRunner
from eulen.data.engine import Database, normalise_database_url
from eulen.data.redis import RedisConnection
from eulen.inference import context as assembly
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.runtime import build_inference_runtime
from eulen.knowledge import retrieval
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.evaluation import tier1
from eulen.knowledge.runtime import build_knowledge_runtime

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
CORPUS_FILE: Final = REPOSITORY_ROOT / "eval" / "thinking" / "corpus.json"
RUNS_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "thinking" / "runs"

EVAL_EMAIL_DOMAIN: Final = "thinking.eval.invalid"
"""`.invalid` is reserved by RFC 2606 and can never be delivered to, the same reason
`tools/gold_answers.py` gives for its own accounts."""


class ArmEffort(StrEnum):
    """The route's whole accepted vocabulary, measured rather than assumed
    (`eval/thinking/route_contract.json`).

    Separate from `ReasoningEffort` on purpose, and the separation is the point.
    `ReasoningEffort` is the vocabulary Eulen **emits** — `none`, `minimal` and `xhigh` are
    outside it by decision and by disuse, and an experiment is not a reason to widen the
    product's enum. This is the vocabulary the **route accepts**, which is a larger set,
    and it exists in this harness rather than in `eulen/` for exactly that reason.

    It is a `StrEnum` rather than a bare string because `InferenceClient.payload` serialises
    `request.effort.value`: the arm has to be a member of *some* enum to reach the wire, and
    it must not be a member of the product's.

    `none` is present because it is the reference point that says what thinking is worth at
    all, and it is **ineligible for selection** — §9.5 excludes it by founder decision.
    Measuring a state is not proposing it.
    """

    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


ARMS: Final[tuple[str, ...]] = tuple(effort.value for effort in ArmEffort)

DIAL: Final = ReasoningTemperature.MEDIUM
"""The dial position every arm's account sits at.

Held constant for the same reason everything else is: the arm pins the wire effort
directly, so a varying dial would be a second manipulation. Medium is
`DEFAULT_REASONING_TEMPERATURE`, so the metered action — and therefore the credit weight
each turn is charged — is the one a new account would actually incur.
"""

LANGUAGES: Final[tuple[str, ...]] = ("en", "ar")

DEFAULT_SEED: Final = 20260919
DEFAULT_CONCURRENCY: Final = 4

EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2
"""Three outcomes, matching `tools/gold_answers.py`'s: a turn that failed to answer is a
hole in the evidence and the run says so; an unconfigured provider is a broken harness,
which is a different problem."""


class PinnedEffortRunner(TurnRunner):
    """The production runner with one thing pinned, and two things observed.

    `effort` returns the arm's wire value instead of consulting the ladder. Every other
    step — classification, the descent, assembly, streaming, citation enforcement,
    persistence, settlement — is `TurnRunner`'s own.

    `ground` and `assemble` are overridden to keep what the real implementations returned,
    the same recorder pattern `tools/gold_answers.py` uses: the judge needs the passages
    that actually reached region B, and `run` yields stream events rather than returning
    them. Nothing is recomputed and no second retrieval is issued.

    Per-turn state on a shared object is normally the bug `TurnRunner`'s own docstring
    warns about. It is safe here and the constraint is enforced rather than assumed: one
    runner is constructed per concurrent worker and runs one turn at a time, and `take`
    clears what it returns so a second read cannot report the previous turn's passages.
    """

    def __init__(self, *, arm: ArmEffort, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._arm = arm
        self._grounding: retrieval.Grounding | None = None
        self._assembly: assembly.Assembly | None = None

    def effort(self, dial: ReasoningTemperature) -> ReasoningEffort:
        """The arm's pinned wire effort, ignoring the ladder.

        The declared type stays `ReasoningEffort` because that is what `TurnRunner.effort`
        promises and what `InferenceRequest` holds. What is returned is an `ArmEffort`,
        which is a `StrEnum` over the route's larger accepted set; both serialise through
        the same `request.effort.value` access, and the wider vocabulary stays in this
        harness rather than leaking into the product's enum.
        """
        return self._arm  # type: ignore[return-value]

    async def ground(self, prepared: Prepared, decision: Any) -> retrieval.Grounding:
        grounding = await super().ground(prepared, decision)
        self._grounding = grounding
        return grounding

    def assemble(self, prepared: Prepared, grounding: retrieval.Grounding) -> assembly.Assembly:
        assembled = super().assemble(prepared, grounding)
        self._assembly = assembled
        return assembled

    def take(self) -> tuple[tuple[str, ...], int]:
        """The passage texts that reached region B and the count, clearing the recording.

        The slice is `len(passages) - dropped_passages`, the count `assemble` actually
        rendered. Writing all of them would credit the judge with material the model never
        saw.
        """
        grounding, assembled = self._grounding, self._assembly
        self._grounding, self._assembly = None, None
        if grounding is None or assembled is None or not grounding.needed:
            return (), 0
        included = max(len(grounding.passages) - assembled.dropped_passages, 0)
        return tuple(p.text for p in grounding.passages[:included]), included


@dataclass(frozen=True, slots=True)
class Unit:
    """One scenario, in one language, at one arm — the thing that is shuffled."""

    scenario_id: str
    language: str
    arm: ArmEffort

    @property
    def key(self) -> str:
        return f"{self.scenario_id}|{self.language}|{self.arm.value}"


def _database_name() -> str:
    return f"eulen_thinking_{uuid.uuid4().hex}"


def _with_database(url: str, name: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{name}"))


async def _create_scratch(admin_url: str, connect_args: dict[str, Any], name: str) -> None:
    from alembic import command
    from alembic.config import Config as AlembicConfig
    from sqlalchemy import Connection, text

    def upgrade(connection: Connection) -> None:
        config = AlembicConfig(str(REPOSITORY_ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    admin = create_async_engine(admin_url, connect_args=connect_args, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        await admin.dispose()

    engine = create_async_engine(_with_database(admin_url, name), connect_args=connect_args)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(upgrade)
    finally:
        await engine.dispose()


async def _drop_scratch(admin_url: str, connect_args: dict[str, Any], name: str) -> None:
    from sqlalchemy import text

    admin = create_async_engine(admin_url, connect_args=connect_args, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


def load_corpus() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(CORPUS_FILE.read_text(encoding="utf-8"))
    return loaded


async def _students(
    database: Database,
    scenarios: list[dict[str, Any]],
    *,
    dial: ReasoningTemperature = DIAL,
) -> dict[tuple[str | None, str | None, str], uuid.UUID]:
    """One account per (university, major, language) the corpus names.

    Language is part of the key because `users.language` is what `region_a` and the
    retrieval request read, and a single account cannot be an Arabic and an English student
    at once. Escape rather than Idle for the reason `tools/gold_answers.py` gives: Idle's
    window holds fewer credits than this run spends, and a bucket that hard-blocked halfway
    through would leave the evidence half-written.

    The row is written directly rather than through `subscriptions.transition`, also for
    that module's reason: every `TransitionReason` names something that did not happen here.

    `dial` is a parameter rather than this module's constant because the stored preference
    is what `TurnRunner` reads to pick an effort, so an account can sit at exactly one
    position of it. A caller that needs several — `tools/economics_calibration.py` measures
    all three charged positions in one database — builds one set of accounts per position,
    which is why the address carries the dial as well as the index.
    """
    scopes = sorted(
        {(s["university"], s["major"], language) for s in scenarios for language in LANGUAGES},
        key=lambda item: (item[0] or "", item[1] or "", item[2]),
    )
    students: dict[tuple[str | None, str | None, str], uuid.UUID] = {}
    async with database.session() as session:
        for index, (university, major, language) in enumerate(scopes):
            user = User(
                email=f"thinking-{dial.value}-{index}@{EVAL_EMAIL_DOMAIN}",
                university_id=tier1.scope_id(university),
                major_id=tier1.scope_id(major),
                preferred_language=Language(language),
                reasoning_default=dial,
            )
            session.add(user)
            await session.flush()
            session.add(
                Subscription(user_id=user.id, tier=Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
            )
            await session.flush()
            students[(university, major, language)] = user.id
    return students


async def _settlement(database: Database, generation_id: uuid.UUID) -> dict[str, Any]:
    """What the turn was recorded as having cost, read from the production rows.

    `generations` carries the effort that went on the wire and the generation call's own
    usage; `credit_ledger` carries the settlement, the real dollars and the token counts
    **summed across every model call attributed to the action** — which for a chat turn is
    the generation plus the router call that ran inside the same reservation (§18.6).

    Read rather than recomputed. A harness that re-derived the cost from the stream would
    be measuring its own arithmetic instead of the ledger the product actually writes.
    """
    async with database.session() as session:
        generation = await session.get(Generation, generation_id)
        row: dict[str, Any] = {
            "wire_effort": generation.reasoning_effort if generation else None,
            "status": generation.status.value if generation else None,
            "generation_input_tokens": generation.usage_input_tokens if generation else None,
            "generation_cached_input_tokens": (
                generation.usage_cached_input_tokens if generation else None
            ),
            "generation_output_tokens": generation.usage_output_tokens if generation else None,
            "generation_reasoning_tokens": (
                generation.usage_reasoning_tokens if generation else None
            ),
            "estimated_input_tokens": generation.estimated_input_tokens if generation else None,
        }
        reservation_id = generation.reservation_id if generation else None
        if reservation_id is None:
            return row
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalars().first()
        if entry is None:
            return row
        row.update(
            {
                "estimated_credits": str(entry.estimated_credits),
                "settled_credits": (
                    None if entry.settled_credits is None else str(entry.settled_credits)
                ),
                "real_cost_usd": None if entry.real_cost_usd is None else str(entry.real_cost_usd),
                "action_input_tokens": entry.usage_input_tokens,
                "action_cached_input_tokens": entry.usage_cached_input_tokens,
                "action_output_tokens": entry.usage_output_tokens,
                "ledger_status": entry.status.value,
            }
        )
        return row


async def run_unit(
    runner: PinnedEffortRunner,
    database: Database,
    *,
    unit: Unit,
    scenario: dict[str, Any],
    user_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """One scenario's three turns, in one language, at one arm, on one thread."""
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            raise RuntimeError(f"the evaluation account for {unit.key} is missing")
        thread = await chat_service.create_thread(session, user_id)
        session.expunge(user)
        session.expunge(thread)

    async with database.session() as session:
        subscription = await resolve_subscription(session, user_id)
        session.expunge(subscription)

    rows: list[dict[str, Any]] = []
    for turn in scenario["turns"]:
        question = turn[unit.language]

        # The production parent rule, from `chat/router.py`: the last message on the
        # active path, or nothing on the first turn.
        async with database.session() as session:
            path = await chat_service.active_path(session, thread.id)
            parent = path[-1] if path else None
            if parent is not None:
                session.expunge(parent)

        prepared = await runner.prepare(
            user=user,
            thread=thread,
            content=question,
            university=scenario["university"],
            major=scenario["major"],
            parent=parent,
            idempotency_key=None,
        )

        answer: list[str] = []
        reasoning_characters = 0
        usage: dict[str, int] = {}
        error: str | None = None
        first_delta: float | None = None
        started = time.perf_counter()
        async for event in runner.run(prepared, subscription):
            if event.kind is EventKind.DELTA:
                if first_delta is None:
                    first_delta = time.perf_counter() - started
                answer.append(str(event.data.get("text", "")))
            elif event.kind is EventKind.REASONING:
                reasoning_characters += len(str(event.data.get("text", "")))
            elif event.kind is EventKind.USAGE:
                usage = {str(k): int(v) for k, v in event.data.items() if isinstance(v, int)}
            elif event.kind is EventKind.ERROR:
                error = str(event.data.get("code", "unknown"))
        latency = time.perf_counter() - started

        contexts, passage_count = runner.take()
        settlement = await _settlement(database, prepared.generation_id)

        rows.append(
            {
                "unit": unit.key,
                "arm": unit.arm.value,
                "scenario_id": unit.scenario_id,
                "family": scenario["family"],
                "split": scenario["split"],
                "expects_grounding": scenario["grounded"],
                "language": unit.language,
                "turn": turn["n"],
                "thread_id": str(thread.id),
                "generation_id": str(prepared.generation_id),
                "question": question,
                "answer": "".join(answer),
                "answer_characters": len("".join(answer)),
                "answer_words": len("".join(answer).split()),
                "reasoning_characters": reasoning_characters,
                "grounded": passage_count > 0,
                "passage_count": passage_count,
                "retrieved_contexts": list(contexts),
                "latency_seconds": round(latency, 3),
                "first_delta_seconds": None if first_delta is None else round(first_delta, 3),
                "stream_usage": usage,
                "error": error,
                **settlement,
            }
        )
        if error is not None:
            # The rest of the scenario depends on this turn, so a failure here makes the
            # remaining turns incomparable rather than merely missing. Recorded and stopped.
            break
    return rows


def _already_done(path: Path) -> set[str]:
    """Unit keys already **complete and clean** in the output, so `--resume` is exact.

    A unit counts as done only when all three of its turns are present *and none of them
    failed*. Two reasons, and the second is the one that matters:

    - A half-written scenario resumed from the middle would answer turn 3 with turn 2
      missing from its context.
    - A turn that failed took the rest of its scenario down with it (`run_unit` stops at
      the first error, because the turns depend on each other), so a unit holding an
      error is not a unit with a gap — it is a unit whose later turns were never asked.
      Counting it done would bake a provider outage into the evidence.

    The failed rows stay in the file. They are the record of what the provider did, and
    `_deduplicate` is what stops the retry's rows and the failure's rows being counted
    twice.
    """
    if not path.exists():
        return set()
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    # **Deduplicated first**, which is the whole correctness of this function. A unit whose
    # turn failed in an earlier pass and succeeded in a later one still has the failed row
    # in the file -- that row is the record of the outage and is not deleted. Reading the
    # raw lines would see the failure, call the unit unfinished, and re-run turns that are
    # already answered: hours of provider time to replace evidence that was already good.
    counts: dict[str, int] = {}
    failed: set[str] = set()
    for row in deduplicate(rows):
        counts[row["unit"]] = counts.get(row["unit"], 0) + 1
        if row.get("error") is not None:
            failed.add(row["unit"])
    return {unit for unit, count in counts.items() if count >= 3 and unit not in failed}


def deduplicate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per (unit, turn): the successful attempt, or the last failure.

    A resumed run appends rather than rewriting, so a unit retried after a provider
    outage has rows from both attempts under the same ids. Every reader wants the same
    thing from that — the turn as it was finally answered — and a reader that summed both
    would count one turn's tokens, latency and dollars twice.

    Preferring a success over a failure rather than simply taking the last row, because
    the two are not interchangeable: a failed row has no usage, no cost and no answer, and
    letting one shadow a real answer would silently drop the measurement.
    """
    best: dict[tuple[str, int], dict[str, Any]] = {}
    for row in rows:
        key = (row["unit"], int(row["turn"]))
        held = best.get(key)
        if held is None:
            best[key] = row
            continue
        held_failed = held.get("error") is not None
        row_failed = row.get("error") is not None
        # Keep the held row only when it succeeded and this one did not; otherwise the
        # later row wins, which resolves success-over-failure and last-of-equals at once.
        if held_failed or not row_failed:
            best[key] = row
    return list(best.values())


async def sweep(
    *,
    split: str,
    label: str | None,
    arms: tuple[str, ...],
    languages: tuple[str, ...],
    scenario_filter: tuple[str, ...],
    seed: int,
    concurrency: int,
    resume: bool,
    limit: int | None,
) -> tuple[int, dict[str, Any]]:
    corpus = load_corpus()
    scenarios = [s for s in corpus["scenarios"] if s["split"] == split]
    if scenario_filter:
        scenarios = [s for s in scenarios if s["id"] in scenario_filter]
    if not scenarios:
        return EXIT_UNRUNNABLE, {"error": f"no scenarios match split {split!r}"}

    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}
    if settings.database_url is None:
        return EXIT_UNRUNNABLE, {"error": "DATABASE_URL is not set, so there is nowhere to run."}

    RUNS_DIRECTORY.mkdir(parents=True, exist_ok=True)
    output = RUNS_DIRECTORY / f"{label or split}.jsonl"
    done = _already_done(output) if resume else set()
    if not resume:
        output.write_text("", encoding="utf-8")

    units = [
        Unit(scenario_id=s["id"], language=language, arm=ArmEffort(arm))
        for s in scenarios
        for language in languages
        for arm in arms
    ]
    random.Random(seed).shuffle(units)
    units = [u for u in units if u.key not in done]
    if limit is not None:
        units = units[:limit]

    by_id = {s["id"]: s for s in scenarios}
    admin_url, connect_args = normalise_database_url(settings.database_url)
    name = _database_name()
    written = 0
    failures: list[dict[str, str]] = []
    write_lock = asyncio.Lock()

    await _create_scratch(admin_url, connect_args, name)
    try:
        scratch = settings.model_copy(update={"database_url": _with_database(admin_url, name)})
        database = Database(scratch)
        redis = RedisConnection(scratch)
        async with httpx2.AsyncClient() as http:
            metering = CreditService(
                scratch,
                BucketEngine(redis),
                build_cost_ledger_stream(scratch, http),
                overage_purchasable=False,
            )
            inference = build_inference_runtime(scratch, database, redis, metering)
            knowledge = build_knowledge_runtime(scratch, database, redis, metering, http)
            try:
                gold = gold_set.load(REPOSITORY_ROOT / "eval" / "gold" / "v1")
                async with database.session() as session:
                    await tier1.load_corpus(session, gold)
                students = await _students(database, scenarios)

                def build_runner(arm: ArmEffort) -> PinnedEffortRunner:
                    return PinnedEffortRunner(
                        arm=arm,
                        database=database,
                        metered=inference.metered,
                        stream=GenerationStream(redis),
                        knowledge=knowledge,
                        context_budget=scratch.context_budget_tokens,
                        attachment_byte_budget=scratch.inference_attachment_byte_budget,
                        embed=build_embedder(scratch, inference),
                    )

                queue: asyncio.Queue[Unit] = asyncio.Queue()
                for unit in units:
                    queue.put_nowait(unit)

                async def worker(index: int) -> None:
                    nonlocal written
                    while True:
                        try:
                            unit = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            return
                        scenario = by_id[unit.scenario_id]
                        runner = build_runner(unit.arm)
                        try:
                            rows = await run_unit(
                                runner,
                                database,
                                unit=unit,
                                scenario=scenario,
                                user_id=students[
                                    (scenario["university"], scenario["major"], unit.language)
                                ],
                            )
                        except Exception as failure:
                            failures.append({"unit": unit.key, "error": repr(failure)})
                            print(f"[{index}] FAILED {unit.key}: {failure!r}", flush=True)  # noqa: T201
                            continue
                        async with write_lock:
                            with output.open("a", encoding="utf-8") as handle:
                                for row in rows:
                                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                            written += len(rows)
                        answered = sum(1 for row in rows if row["error"] is None)
                        print(  # noqa: T201
                            f"[{index}] {unit.key} {answered}/3 turns "
                            f"{sum(row['latency_seconds'] for row in rows):.0f}s "
                            f"({written} rows)",
                            flush=True,
                        )

                await asyncio.gather(*(worker(i) for i in range(max(1, concurrency))))
            finally:
                await database.dispose()
                await redis.close()
    finally:
        await _drop_scratch(admin_url, connect_args, name)

    payload: dict[str, Any] = {
        "wrote": str(output),
        "split": split,
        "label": label,
        "arms": list(arms),
        "languages": list(languages),
        "scenarios": len(scenarios),
        "units_requested": len(units),
        "rows_written": written,
        "resumed_from_units": len(done),
        "seed": seed,
        "concurrency": concurrency,
        "dial": DIAL.value,
        "model": settings.inference_model,
        "input_price_per_million": settings.inference_input_price_per_million,
        "output_price_per_million": settings.inference_output_price_per_million,
        "cached_input_price_per_million": settings.inference_cached_input_price_per_million,
        "failures": failures,
    }
    return (EXIT_INCOMPLETE if failures else EXIT_OK), payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="thinking_effort",
        description="Run eval/thinking's corpus through the production turn path at every "
        "reasoning effort the route accepts.",
    )
    parser.add_argument("--split", default="primary", choices=("primary", "holdout"))
    parser.add_argument(
        "--label",
        default=None,
        help="Write to eval/thinking/runs/<label>.jsonl instead of <split>.jsonl. For a "
        "sub-run that must not mix with the main one — the serial latency confirmation "
        "measures the same arms under different conditions, and averaging the two would "
        "report neither.",
    )
    parser.add_argument(
        "--arm", action="append", choices=list(ARMS), help="Run only this arm. Repeatable."
    )
    parser.add_argument("--language", action="append", choices=list(LANGUAGES), help="Repeatable.")
    parser.add_argument("--scenario", action="append", help="Run only this scenario. Repeatable.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--limit", type=int, default=None, help="Run only the first N units.")
    parser.add_argument(
        "--resume", action="store_true", help="Skip units already complete in the output."
    )
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    status, payload = asyncio.run(
        sweep(
            split=arguments.split,
            label=arguments.label,
            arms=tuple(arguments.arm) if arguments.arm else ARMS,
            languages=tuple(arguments.language) if arguments.language else LANGUAGES,
            scenario_filter=tuple(arguments.scenario) if arguments.scenario else (),
            seed=arguments.seed,
            concurrency=arguments.concurrency,
            resume=arguments.resume,
            limit=arguments.limit,
        )
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False))  # noqa: T201
    return status


if __name__ == "__main__":
    raise SystemExit(main())
