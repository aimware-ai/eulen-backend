"""The router, measured through the path production runs it on (C4).

```
uv run --env-file .env python -m tools.free_stack_router --split heldout --network <label>
```

**What the tuning campaign measured, and what it did not.** `tools.free_stack_translation.ask_terms`
asked the model for English terms with a prompt of its own — the router's instruction wrapped
inside another prompt — through a bare chat-completion call, at temperature zero, with no region A,
no history, no structured-output stack and no metering. It established that a model *can* produce
an English term set for an Arabic question. It did not establish what the shipping router produces,
which is what the retrieval arms then relied on: the router is one structured call through
`MeteredInference.Turn.parse` (schema validation, a bounded retry, §20.2 admission), behind region
A's system prompt, at the internal reasoning rung, with the instruction appended as a trailing
message (`eulen/knowledge/routing.py`).

**This drives that call itself.** For each query it does what `chat/turn.py` does before retrieval —
`TurnRunner.prepare` for the student's turn, then `TurnRunner.classify` inside the metered turn a
real message opens — against a scratch database and the real inference route, and records:

- the whole `RoutingDecision` (the language it detected, the English terms and phrases, the scope
  hint, whether it thought retrieval was needed and which sources it named), because the `after` arm
  of the campaign asks retrieval what production asks, and production asks what the router said;
- the cost and latency of the call as metered — the tokens by kind and the credits the student is
  charged — which the ad hoc measurement could not produce;
- whether the decision was the router's or its fallback (`RoutingDecision.unavailable()`), because a
  classifier outage is a different fact from a classification.

The student is a fresh Max account, so the escalation clause is sent and region A carries the
student's interface language. One turn per thread and no history: a first message, the case the
retrieval question is about. A follow-up's terms depend on what it refers back to, which is a
different measurement of a different set of questions.

**Its model spend is real product spend, as `tools.gold_answers`'.** These are metered turns by a
real account against real buckets; tagging them as development spend would invent a second meaning
for a row the metered path already writes correctly.
"""

from __future__ import annotations

import argparse
import asyncio
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.metering import Action, Attribution
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import service as chat_service
from eulen.chat.compaction import SummaryCache
from eulen.chat.streaming import GenerationStream
from eulen.chat.turn import TurnRunner
from eulen.data.engine import Database
from eulen.data.redis import Cache
from eulen.knowledge import routing
from eulen.knowledge.runtime import build_knowledge_runtime
from tools import free_stack_data as data
from tools import free_stack_provenance as provenance
from tools import free_stack_split as split
from tools.free_stack_v2 import append, load_queries
from tools.scratch import ScratchDatabase, harness_redis

EMAIL_DOMAIN: Final = "router.eval.invalid"
"""`.invalid` is reserved by RFC 2606 and can never be delivered to."""


async def _no_queue() -> None:
    """The `on_queued` callback: nobody is watching this turn's status."""


async def measure(split_: data.Split, *, network: str, per_language: int, resume: bool) -> int:
    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        print("unrunnable: the inference provider is not configured")  # noqa: T201 — CLI
        return 2
    if settings.database_url is None:
        print("unrunnable: DATABASE_URL is not set, so there is nowhere to run")  # noqa: T201
        return 2

    queries = load_queries(split_, per_language=per_language)
    done = (
        {str(event["query_id"]) for event in data.load_events(data.router_path(split_))}
        if resume
        else set()
    )
    todo = [row for row in queries if row.id not in done]

    head = provenance.header(
        "router",
        split=split_.value,
        network=network,
        settings=settings,
        inputs={
            "queries": split.digest(split.queries_of(split_.value)),
            "router_instruction": provenance.digest_text(routing.ROUTING_INSTRUCTION),
            "escalation_clause": provenance.digest_text(routing.ESCALATION_CLAUSE),
        },
    )
    append(data.runs_path(), [head])

    scratch_database = ScratchDatabase(settings.database_url, prefix="eulen_router")
    await scratch_database.create()
    measured = 0
    try:
        scratch = settings.model_copy(update={"database_url": scratch_database.url})
        database = Database(scratch)
        redis = harness_redis(scratch)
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
                registered = sorted(kind.value for kind in knowledge.registry.kinds())
                for row in todo:
                    event = await _classify(
                        runner,
                        inference,
                        database,
                        students[row.language],
                        row,
                        registered=registered,
                        run=str(head["run"]),
                        split_=split_,
                        model=str(settings.inference_model),
                    )
                    append(data.router_path(split_), [event])
                    measured += 1
                    print(  # noqa: T201 — this is a CLI
                        f"{row.id} detected={event['decision']['detected_language']} "
                        f"terms={len(event['decision']['retrieval_terms'])} "
                        f"phrases={len(event['decision']['retrieval_phrases'])} "
                        f"degraded={event['degraded']} {event['latency_ms']}ms",
                        flush=True,
                    )
            finally:
                await database.dispose()
                await redis.close()
    finally:
        await scratch_database.drop()
    print(f"measured {measured} queries")  # noqa: T201 — this is a CLI
    return 0


async def _students(database: Database) -> dict[str, uuid.UUID]:
    """One Max account per interface language.

    Max rather than Idle, so the escalation clause is sent — the tier that can act on it — and
    the window is not exhausted halfway through the set. The subscription row is written
    directly, for the reason `tools.gold_answers._students` gives: every `TransitionReason` names
    something that did not happen here.
    """
    students: dict[str, uuid.UUID] = {}
    async with database.session() as session:
        for language in split.LANGUAGES:
            user = User(
                email=f"router-{language}@{EMAIL_DOMAIN}",
                preferred_language=Language(language),
            )
            session.add(user)
            await session.flush()
            session.add(
                Subscription(user_id=user.id, tier=Tier.MAX, status=SubscriptionStatus.ACTIVE)
            )
            await session.flush()
            students[language] = user.id
    return students


async def _classify(
    runner: TurnRunner,
    inference: Any,
    database: Database,
    user_id: uuid.UUID,
    row: split.Query,
    *,
    registered: list[str],
    run: str,
    split_: data.Split,
    model: str,
) -> dict[str, Any]:
    """One query through `prepare` and the metered `classify`, and what it cost."""
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            raise RuntimeError(f"the evaluation account for {row.id} is missing")
        thread = await chat_service.create_thread(session, user_id)
        subscription = await resolve_subscription(session, user_id)
        session.expunge(user)
        session.expunge(thread)
        session.expunge(subscription)

    prepared = await runner.prepare(
        user=user,
        thread=thread,
        content=row.text,
        university=None,
        major=None,
        parent=None,
        idempotency_key=None,
    )
    async with inference.metered.turn(subscription, action=Action.REASONING_MESSAGE) as turn:
        started = time.monotonic()
        decision = await runner.classify(turn, prepared, subscription, _no_queue)
        latency_ms = int((time.monotonic() - started) * 1000)
        usage = [
            {
                "purpose": recorded.call.purpose.value,
                "input_tokens": recorded.call.input_tokens,
                "cached_input_tokens": recorded.call.cached_input_tokens,
                "output_tokens": recorded.call.output_tokens,
                "estimated": recorded.call.estimated,
                "attribution": recorded.attribution.value,
                "cause": recorded.cause.value if recorded.cause else None,
            }
            for recorded in turn.recorded
            if recorded.call.purpose.value == "router"
        ]
        student = [made for made in turn.recorded if made.attribution is Attribution.STUDENT]
        priced = inference.metered.credits.price_calls(turn.reservation, student)
        charged = str(sum((line.credits for line in priced), Decimal(0)))
    return {
        "kind": "decision",
        "schema": data.SCHEMA,
        "run": run,
        "split": split_.value,
        "query_id": row.id,
        "language": row.language,
        "recorded_at": datetime.now(UTC).isoformat(),
        "decision": decision.model_dump(mode="json"),
        "degraded": decision.model_copy(update={"detected_language": None})
        == routing.RoutingDecision.unavailable(),
        "latency_ms": latency_ms,
        "usage": usage,
        "credits_all_calls": charged,
        "registered": registered,
        "escalation": True,
        "model": model,
        "path": (
            "TurnRunner.prepare -> MeteredInference.turn -> TurnRunner.classify -> Router.classify"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=[s.value for s in data.Split], required=True)
    parser.add_argument("--network", default="unlabelled")
    parser.add_argument("--limit-queries", type=int, default=0, help="per language")
    parser.add_argument("--resume", action="store_true", help="skip queries already decided")
    arguments = parser.parse_args(argv)
    return asyncio.run(
        measure(
            data.Split(arguments.split),
            network=arguments.network,
            per_language=arguments.limit_queries,
            resume=arguments.resume,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
