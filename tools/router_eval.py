"""The router's retrieval decision, measured where it must retrieve and where it must not (§10.2).

```
uv run --env-file .env python -m tools.router_eval --label <arm> [--sets gold c4 conversational]
```

**Why this exists.** `RoutingDecision.needs_retrieval` decides whether a turn is grounded at all.
A router that answers "no" to a research question produces the ungrounded-confidence answer
§6.2 forbids; one that answers "yes" to "thanks" spends a retrieval round trip on nothing. The
gold generation of 2026-10-21 found the first failure on 12 English and 4 Arabic gold questions,
and the C4 router records on 6 to 26 percent of each split's research questions, so the
founder's follow-up (2026-10-21) measures the decision on three sets:

- `gold`: the 211 questions of `eval/gold/v2`, every one a research question (expected: retrieve);
- `c4`: the 500 authored queries of C4's three splits (`tools.free_stack_split`); expected:
  retrieve;
- `conversational`: `eval/router/conversational-v1.jsonl`, 100 turns authored for this
  measurement (50 English, 50 Arabic), each labelled by construction. Some are seeded with the
  prior exchange they refer to. Social turns, requests about the assistant, rewrites and
  clarifications of the previous answer, and study planning are expected not to retrieve. A
  follow-up that opens a new topic, a bare topic, a greeting carrying a question and a short
  factual academic question are expected to retrieve.

**It drives the shipping call.** As `tools.free_stack_router` does: `TurnRunner.prepare` for the
turn, then `TurnRunner.classify` inside the metered turn a real message opens, against a scratch
database and the real inference route. The student is a fresh Escape account per interface
language, so the escalation clause is sent. Each case gets a thread of its own, and a seeded
exchange is written into it before the turn, so the router sees the history it would see in the
product.

**What it records.** For each case it records the decision, whether it was the router's or
its fallback (`RoutingDecision.unavailable()`), the router calls' tokens, and the latency. Per
set and language, the summary gives:
- the share retrieved where retrieval was expected, and the share not retrieved where it
  was not;
- how many cases fell back;
- the output-token and latency quantiles, with the longest call, which is where a runaway shows;
- the dollar cost, at the price catalog's current version.

Its spend is real product spend, as `tools.gold_answers`' is: metered turns by real accounts.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.metering import MESSAGE_ACTION
from eulen.accounts.models import Language, User
from eulen.accounts.pricing import catalog
from eulen.accounts.pricing.holds import serving_configuration
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.analytics.tinybird import build_cost_ledger_stream
from eulen.chat import service as chat_service
from eulen.chat.compaction import SummaryCache
from eulen.chat.models import MessageRole
from eulen.chat.streaming import GenerationStream
from eulen.chat.turn import TurnRunner
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from eulen.knowledge import routing
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.runtime import build_knowledge_runtime
from tools import free_stack_split
from tools.scratch import ScratchDatabase

REPOSITORY_ROOT: Final = Path(__file__).resolve().parents[1]
DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "router"
CONVERSATIONAL: Final = DIRECTORY / "conversational-v1.jsonl"
SETS: Final = ("gold", "c4", "conversational")
LANGUAGES: Final = ("en", "ar")
EMAIL_DOMAIN: Final = "router-eval.invalid"
"""`.invalid` is reserved by RFC 2606 and can never be delivered to."""

DEFAULT_CONCURRENCY: Final = 8
"""Concurrent classifications. The product classifies many turns at once in one process; eight
keeps a run of 811 cases to minutes without approaching the route's concurrency limit."""


@dataclass(frozen=True, slots=True)
class Case:
    """One message to classify, and what the classification should say."""

    id: str
    set: str
    language: str
    category: str
    text: str
    expected: bool
    history: tuple[tuple[str, str], ...] = ()


def cases(sets: tuple[str, ...]) -> list[Case]:
    """Every case of the named sets, in a fixed order."""
    found: list[Case] = []
    if "gold" in sets:
        gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
        found += [
            Case(pair.id, "gold", pair.language, "gold", pair.query, True) for pair in gold.pairs
        ]
    if "c4" in sets:
        for split in ("tuning", "heldout", "confirm"):
            found += [
                Case(query.id, "c4", query.language, f"c4-{split}", query.text, True)
                for query in free_stack_split.queries_of(split)
            ]
    if "conversational" in sets:
        for line in CONVERSATIONAL.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            found.append(
                Case(
                    row["id"],
                    "conversational",
                    row["language"],
                    row["category"],
                    row["text"],
                    bool(row["expected_needs_retrieval"]),
                    tuple((turn["role"], turn["content"]) for turn in row.get("history", ())),
                )
            )
    return found


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _commit() -> dict[str, Any]:
    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments], cwd=REPOSITORY_ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()

    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


async def _no_queue() -> None:
    """The `on_queued` callback: nobody is watching this turn's status."""


async def _students(database: Database) -> dict[str, uuid.UUID]:
    """One Escape account per interface language, so the escalation clause is sent.

    The subscription row is written directly, for the reason `tools.gold_answers._students`
    gives: every `TransitionReason` names something that did not happen here.
    """
    students: dict[str, uuid.UUID] = {}
    async with database.session() as session:
        for language in LANGUAGES:
            user = User(
                email=f"router-{language}@{EMAIL_DOMAIN}", preferred_language=Language(language)
            )
            session.add(user)
            await session.flush()
            session.add(
                Subscription(user_id=user.id, tier=Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
            )
            await session.flush()
            students[language] = user.id
    return students


async def _classify(
    runner: TurnRunner, inference: Any, database: Database, user_id: uuid.UUID, case: Case
) -> dict[str, Any]:
    """One case through `prepare` and the metered `classify`, and what it cost."""
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            raise RuntimeError(f"the evaluation account for {case.id} is missing")
        thread = await chat_service.create_thread(session, user_id)
        parent = None
        for role, content in case.history:
            parent = await chat_service.append(
                session,
                thread,
                role=MessageRole(role),
                content=content,
                parent=parent,
                author=user_id,
            )
        subscription = await resolve_subscription(session, user_id)
        for row in (user, thread, subscription, *((parent,) if parent is not None else ())):
            session.expunge(row)

    prepared = await runner.prepare(
        user=user,
        thread=thread,
        content=case.text,
        university=None,
        major=None,
        parent=parent,
        idempotency_key=None,
    )
    async with inference.metered.turn(subscription, action=MESSAGE_ACTION[prepared.dial]) as turn:
        started = time.monotonic()
        decision = await runner.classify(turn, prepared, subscription, _no_queue)
        latency_ms = int((time.monotonic() - started) * 1000)
        calls = [
            {
                "input_tokens": recorded.call.input_tokens,
                "cached_input_tokens": recorded.call.cached_input_tokens,
                "output_tokens": recorded.call.output_tokens,
            }
            for recorded in turn.recorded
            if recorded.call.purpose.value == "router"
        ]
    return {
        "id": case.id,
        "set": case.set,
        "language": case.language,
        "category": case.category,
        "expected": case.expected,
        "history_turns": len(case.history),
        "needs_retrieval": decision.needs_retrieval,
        "degraded": decision.model_copy(update={"detected_language": None})
        == routing.RoutingDecision.unavailable(),
        "sources": [kind.value for kind in decision.sources],
        "retrieval_terms": decision.retrieval_terms,
        "retrieval_phrases": decision.retrieval_phrases,
        "detected_language": decision.detected_language,
        "latency_ms": latency_ms,
        "calls": calls,
    }


def _quantile(values: list[int], share: float) -> int | None:
    """The nearest-rank quantile, as `pricing.holds.quantile` takes it."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)), 1) - 1]


def summarise(events: list[dict[str, Any]], price: catalog.ModelPrice) -> dict[str, Any]:
    """Per set and language: the decision against its label, fallbacks, tokens, latency, cost."""
    summary: dict[str, Any] = {}
    for name in SETS:
        for language in LANGUAGES:
            rows = [e for e in events if e["set"] == name and e["language"] == language]
            if not rows:
                continue
            classified = [e for e in rows if not e["degraded"]]
            want = [e for e in classified if e["expected"]]
            avoid = [e for e in classified if not e["expected"]]
            outputs = [sum(c["output_tokens"] for c in e["calls"]) for e in rows]
            latencies = [e["latency_ms"] for e in rows]
            cost = sum(
                (
                    price.cost_usd(
                        input_tokens=c["input_tokens"],
                        cached_input_tokens=c["cached_input_tokens"],
                        output_tokens=c["output_tokens"],
                    )
                    for e in rows
                    for c in e["calls"]
                ),
                Decimal(0),
            )
            summary[f"{name}:{language}"] = {
                "cases": len(rows),
                "fell_back": len(rows) - len(classified),
                "retrieve_expected": len(want),
                "retrieved_when_expected": sum(e["needs_retrieval"] for e in want),
                "retrieval_recall": (
                    round(sum(e["needs_retrieval"] for e in want) / len(want), 4) if want else None
                ),
                "missed": sorted(e["id"] for e in want if not e["needs_retrieval"]),
                "no_retrieval_expected": len(avoid),
                "not_retrieved_when_expected": sum(not e["needs_retrieval"] for e in avoid),
                "no_retrieval_specificity": (
                    round(sum(not e["needs_retrieval"] for e in avoid) / len(avoid), 4)
                    if avoid
                    else None
                ),
                "over_retrieved": sorted(e["id"] for e in avoid if e["needs_retrieval"]),
                "output_tokens": {
                    "p50": _quantile(outputs, 0.5),
                    "p95": _quantile(outputs, 0.95),
                    "p99": _quantile(outputs, 0.99),
                    "max": max(outputs),
                },
                "latency_ms": {
                    "p50": _quantile(latencies, 0.5),
                    "p95": _quantile(latencies, 0.95),
                    "p99": _quantile(latencies, 0.99),
                    "max": max(latencies),
                },
                "cost_usd": str(cost.quantize(Decimal("0.000001"))),
            }
    return summary


async def measure(label: str, sets: tuple[str, ...], concurrency: int) -> int:
    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        print("unrunnable: the inference provider is not configured")  # noqa: T201 — CLI
        return 2
    if settings.database_url is None:
        print("unrunnable: DATABASE_URL is not set, so there is nowhere to run")  # noqa: T201
        return 2

    provenance = _commit()  # before anything is written, so a clean tree reads as clean
    todo = cases(sets)
    configuration = serving_configuration(settings)
    key = catalog.ModelKey(
        provider=configuration["provider"],
        model=configuration["model"],
        service_tier=configuration["service_tier"],
    )
    price = catalog.default_catalog().model_price(key, datetime.now(UTC))
    runs = DIRECTORY / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    events_path = runs / f"{label}.jsonl"
    events_path.write_text("", encoding="utf-8")

    scratch_database = ScratchDatabase(settings.database_url, prefix="eulen_router_eval")
    await scratch_database.create()
    events: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    started_at = datetime.now(UTC).isoformat()
    try:
        scratch = settings.model_copy(update={"database_url": scratch_database.url})
        database = Database(scratch)
        redis = RedisConnection(scratch)
        async with httpx2.AsyncClient() as http:
            metering = CreditService(
                scratch,
                BucketEngine(redis),
                build_cost_ledger_stream(scratch, http),
                database=database,
                overage_purchasable=False,
            )
            from eulen.chat.runtime import build_embedder, memory_lexing
            from eulen.inference.runtime import build_inference_runtime

            inference = build_inference_runtime(scratch, database, redis, metering)
            knowledge = build_knowledge_runtime(scratch, database, redis, metering, http)
            try:
                students = await _students(database)
                runner = TurnRunner(
                    database=database,
                    metered=inference.metered,
                    stream=GenerationStream(redis),
                    knowledge=knowledge,
                    context_budget=scratch.context_budget_tokens,
                    memory_lexing=memory_lexing(scratch),
                    summaries=SummaryCache(Cache(redis)),
                    embed=build_embedder(scratch, inference),
                    embedding_model=scratch.embedding_model,
                )
                gate = asyncio.Semaphore(concurrency)

                async def one(case: Case) -> None:
                    async with gate:
                        try:
                            event = await _classify(
                                runner, inference, database, students[case.language], case
                            )
                        except Exception as failure:
                            failures.append({"id": case.id, "error": repr(failure)})
                            return
                    events.append(event)
                    with events_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(event, ensure_ascii=False) + "\n")

                await asyncio.gather(*(one(case) for case in todo))
            finally:
                await database.dispose()
                await redis.close()
    finally:
        await scratch_database.drop()

    report = {
        "label": label,
        "measured_from": started_at,
        "measured_to": datetime.now(UTC).isoformat(),
        **provenance,
        "model": configuration["model"],
        "provider": configuration["provider"],
        "price_version": price.version,
        "router_instruction_sha256": _digest(routing.ROUTING_INSTRUCTION),
        "escalation_clause_sha256": _digest(routing.ESCALATION_CLAUSE),
        "decision_schema_sha256": _digest(
            json.dumps(routing.RoutingDecision.model_json_schema(), sort_keys=True)
        ),
        "sets": list(sets),
        "concurrency": concurrency,
        "cases": len(todo),
        "failures": failures,
        "events": str(events_path.relative_to(REPOSITORY_ROOT)).replace("\\", "/"),
        "summary": summarise(events, price),
    }
    (DIRECTORY / f"{label}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=1))  # noqa: T201 — CLI
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="the arm's name; names the output files")
    parser.add_argument("--sets", nargs="+", choices=SETS, default=list(SETS))
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    arguments = parser.parse_args(argv)
    return asyncio.run(measure(arguments.label, tuple(arguments.sets), arguments.concurrency))


if __name__ == "__main__":
    raise SystemExit(main())
