"""§33.1 item 2: `w_aux` measured from §25.2's cost stream over real turns.

```
uv run python -m tools.aux_overhead --turns 40 --out eval/launch/aux_overhead.json
```

**What `w_aux` is.** §18.3 reserves `w_aux` credits on every user turn to cover the work
around the answer rather than the answer itself — the five calls §32.57 names (`router`,
`memory_lifecycle`, `compaction`, `title`, `skill_suggestion`). It was initialised at 0.4
and §33.1 item 2 says it is "measured directly from §25.2's ledger as soon as real traffic
exists".

**Why this cannot be read from Postgres.** `credit_ledger` holds one row per metered action
with one `real_cost_usd` — the *sum* of every call the action caused. The split between a
turn's own generation and the work around it exists only in §25.2's per-call stream, where
each row carries its `purpose` and the triggering turn's `reservation_id` (§18.6). So this
measures from that stream and nothing else.

**The stream's sink is local here, and nothing else about it is.** `CostLedgerStream`
speaks Tinybird's Events API: newline-delimited JSON posted to `/v0/events`. This starts an
in-process collector that accepts exactly that request and keeps the rows, and points the
real `CostLedgerStream` at it. The events are the ones production emits, from the same
`CreditService`, carrying the same fields; §32.67 makes the analytics vendor replaceable,
and this is that replaceability used rather than asserted.

**The turns are real, and so is the work after them.** Each turn is driven through
`TurnRunner.prepare` and `TurnRunner.run` — the calls `chat/router.py` makes — and then
`extract_memory` and `generate_title` are invoked with the same context the worker hands
them (`worker.py`'s own wiring is mirrored below). A measurement that ran only the turn
would miss two of the auxiliary purposes and report a coefficient biased low.

**The arithmetic is the production arithmetic.** The four aggregates are
`TinybirdStream.auxiliary_share`'s SQL, clause for clause — distinct reservations, cost
split by `purpose IN AUXILIARY_PURPOSES`, restricted to rows with a `user_id` and a
`reservation_id` — and the coefficient is `tools/ledger.py`'s: auxiliary cost per turn over
`baseline_cost`, the cost of the one Low-reasoning message that defines a credit.

**What it does not claim.** The turns are §10.13's gold questions: academic,
title-as-query, every one a fresh thread. That traffic walks retrieval and titles every
thread, so it is at the heavy end of what `w_aux` covers; conversational follow-ups in a
long thread would carry no title call and trigger compaction instead. The report says so
beside the number. §33.1 item 2 also routes a large divergence back to the founders as a
bucket-sizing question, so this measures and reports — `CREDIT_WEIGHT_AUXILIARY` is not
changed by running it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import threading
from collections import defaultdict
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx2

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import AUXILIARY_PURPOSES, baseline_cost
from eulen.accounts.models import User
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.analytics.tinybird import EVENTS_PATH, build_cost_ledger_stream
from eulen.chat import jobs as chat_jobs
from eulen.chat import service as chat_service
from eulen.chat.runtime import build_chat_runtime
from eulen.chat.streaming import EventKind
from eulen.data.engine import Database, normalise_database_url
from eulen.data.objects import ObjectStorage
from eulen.data.redis import RedisConnection
from eulen.inference.runtime import build_inference_runtime
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.evaluation import tier1
from eulen.knowledge.evaluation.gold import GoldPair
from eulen.knowledge.ingestion.runtime import build_ingestion_runtime
from eulen.knowledge.runtime import build_knowledge_runtime
from tools import gold_answers
from tools.spend import rates_from

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent

EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2

COLLECTOR_TOKEN: Final = "local-collector"
"""The bearer token the collector expects. Not a secret: it authenticates a socket bound
to the loopback interface for the length of one run."""

CONCURRENCY: Final = 4
"""Turns in flight at once. Each is its own thread, reservation and post-turn work, and
`TurnRunner` holds no per-turn state, so they are independent; the bound keeps the run from
contending for provider admission against itself."""

AUXILIARY: Final = frozenset(purpose.value for purpose in AUXILIARY_PURPOSES)

QUANTUM: Final = Decimal("0.0001")
"""The precision every coefficient in the report is stated to."""


class Collector:
    """An in-process stand-in for Tinybird's Events API, holding what it was sent.

    Implements exactly the one request `CostLedgerStream.record` makes — a POST of
    newline-delimited JSON to `/v0/events` with a bearer token — and nothing else. Anything
    unrecognised is refused rather than accepted, so a change to the ingest contract fails
    this run loudly instead of letting it measure an empty stream.
    """

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.refused = 0
        self._lock = threading.Lock()
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                # Read before deciding: answering with the body unread lets the socket close
                # under it, and the client sees a reset instead of the refusal.
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                authorised = self.headers.get("Authorization") == f"Bearer {COLLECTOR_TOKEN}"
                if urlsplit(self.path).path != EVENTS_PATH or not authorised:
                    with collector._lock:
                        collector.refused += 1
                    self.send_response(401 if not authorised else 404)
                    self.end_headers()
                    return
                parsed = [json.loads(line) for line in body.decode("utf-8").splitlines() if line]
                with collector._lock:
                    collector.rows.extend(parsed)
                self.send_response(202)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def __enter__(self) -> Collector:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def share(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """`TinybirdStream.auxiliary_share`'s SQL, clause for clause, over collected rows.

    ``WHERE user_id IS NOT NULL AND reservation_id IS NOT NULL`` — a platform-borne call has
    no turn to be an overhead *of*; ``countDistinct(reservation_id)`` — turns;
    ``sumIf(real_cost_usd, purpose IN (...))`` and its complement — the two costs;
    ``countIf(purpose IN (...))`` — auxiliary calls.
    """
    attributed = [r for r in rows if r.get("user_id") and r.get("reservation_id")]
    turns = {r["reservation_id"] for r in attributed}
    auxiliary = [r for r in attributed if r["purpose"] in AUXILIARY]
    primary = [r for r in attributed if r["purpose"] not in AUXILIARY]
    by_purpose: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "cost": Decimal(0), "input": 0, "cached": 0, "output": 0}
    )
    for row in attributed:
        entry = by_purpose[row["purpose"]]
        entry["calls"] += 1
        entry["cost"] += Decimal(str(row["real_cost_usd"]))
        entry["input"] += int(row.get("input_tokens") or 0)
        entry["cached"] += int(row.get("cached_input_tokens") or 0)
        entry["output"] += int(row.get("output_tokens") or 0)
    per_turn: dict[str, Decimal] = defaultdict(Decimal)
    for row in auxiliary:
        per_turn[row["reservation_id"]] += Decimal(str(row["real_cost_usd"]))
    return {
        "turns": len(turns),
        "auxiliary_calls": len(auxiliary),
        "auxiliary_cost_usd": sum(
            (Decimal(str(r["real_cost_usd"])) for r in auxiliary), Decimal(0)
        ),
        "primary_cost_usd": sum((Decimal(str(r["real_cost_usd"])) for r in primary), Decimal(0)),
        # Tokens beside cost, per purpose: a coefficient that surprises is only checkable
        # if the reader can see which calls are large and whether it is input or output.
        "by_purpose": {
            purpose: {
                "calls": entry["calls"],
                "cost_usd": str(entry["cost"]),
                "mean_input_tokens": round(entry["input"] / entry["calls"]),
                "mean_cached_input_tokens": round(entry["cached"] / entry["calls"]),
                "mean_output_tokens": round(entry["output"] / entry["calls"]),
            }
            for purpose, entry in sorted(by_purpose.items())
        },
        "auxiliary_cost_per_turn": [per_turn.get(t, Decimal(0)) for t in sorted(turns)],
    }


def contributions(
    by_purpose: dict[str, dict[str, Any]], turns: int, baseline: Decimal
) -> dict[str, str]:
    """Each auxiliary purpose's share of the coefficient, in credits per turn.

    They sum to the measured `w_aux`, so the traffic caveat can be read off the
    measurement rather than argued: a follow-up in an existing thread makes no title call,
    and its coefficient is this total less the `title` line.
    """
    return {
        purpose: str((Decimal(entry["cost_usd"]) / Decimal(turns) / baseline).quantize(QUANTUM))
        for purpose, entry in by_purpose.items()
        if purpose in AUXILIARY
    }


def draw(pairs: tuple[GoldPair, ...], size: int) -> tuple[GoldPair, ...]:
    """`size` pairs spread evenly over each language, so neither the first topics in the
    set nor one language dominates the coefficient."""
    chosen: list[GoldPair] = []
    per_language = max(size // len(gold_set.LANGUAGES), 1)
    for language in gold_set.LANGUAGES:
        pool = [pair for pair in pairs if pair.language == language]
        if not pool:
            continue
        step = len(pool) / min(per_language, len(pool))
        chosen.extend(pool[int(i * step)] for i in range(min(per_language, len(pool))))
    return tuple(chosen)


async def _turn(
    runtime: Any, database: Database, pair: GoldPair, user_id: Any, gate: asyncio.Semaphore
) -> str | None:
    """One turn and its post-turn work, exactly as the router and the worker run them."""
    async with gate:
        async with database.session() as session:
            user = await session.get(User, user_id)
            if user is None:
                return f"{pair.id}: the evaluation account is missing"
            thread = await chat_service.create_thread(session, user_id)
            subscription = await resolve_subscription(session, user_id)
            session.expunge(user)
            session.expunge(thread)
            session.expunge(subscription)

        prepared = await runtime.runner.prepare(
            user=user,
            thread=thread,
            content=pair.query,
            university=pair.university,
            major=pair.major,
            parent=None,
            idempotency_key=None,
        )
        async for event in runtime.runner.run(prepared, subscription):
            if event.kind is EventKind.ERROR:
                return f"{pair.id}: {event.data.get('code', 'unknown')}"

        context = {chat_jobs.STATE_KEY: runtime}
        await chat_jobs.extract_memory(context, str(prepared.user_message_id))
        await chat_jobs.generate_title(context, str(prepared.thread.id))
    return None


async def run(directory: Path, *, turns: int) -> tuple[int, dict[str, Any]]:
    base = load_settings(Environment.LOCAL)
    if base.inference_base_url is None or base.inference_model is None:
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}
    if base.database_url is None:
        return EXIT_UNRUNNABLE, {"error": "DATABASE_URL is not set, so there is nowhere to run."}

    gold = gold_set.load(directory)
    pairs = draw(gold.pairs, turns)
    admin_url, connect_args = normalise_database_url(base.database_url)
    name = gold_answers._database_name()
    failures: list[str] = []

    with Collector() as collector:
        settings = base.model_copy(
            update={
                "database_url": gold_answers._with_database(admin_url, name),
                "analytics_api_url": collector.url,
                "analytics_token": COLLECTOR_TOKEN,
            }
        )
        await gold_answers._create_scratch(admin_url, connect_args, name)
        try:
            database = Database(settings)
            redis = RedisConnection(settings)
            async with httpx2.AsyncClient() as http:
                # `worker.py`'s wiring, mirrored: the post-turn jobs are only faithful if they
                # run under the runtime the worker gives them.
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
                )
                try:
                    async with database.session() as session:
                        await tier1.load_corpus(session, gold)
                    students = await gold_answers._students(database, gold)
                    gate = asyncio.Semaphore(CONCURRENCY)
                    outcomes = await asyncio.gather(
                        *(
                            _turn(
                                runtime,
                                database,
                                pair,
                                students[gold_answers._scope_key(pair)],
                                gate,
                            )
                            for pair in pairs
                        ),
                        return_exceptions=True,
                    )
                    for pair, outcome in zip(pairs, outcomes, strict=True):
                        if isinstance(outcome, BaseException):
                            failures.append(f"{pair.id}: {outcome!r}")
                        elif outcome is not None:
                            failures.append(outcome)
                finally:
                    await database.dispose()
                    await redis.close()
        finally:
            await gold_answers._drop_scratch(admin_url, connect_args, name)
        rows = list(collector.rows)
        refused = collector.refused

    return _report(settings, pairs, rows, refused, failures)


def _report(
    settings: AppSettings,
    pairs: tuple[GoldPair, ...],
    rows: list[dict[str, Any]],
    refused: int,
    failures: list[str],
) -> tuple[int, dict[str, Any]]:
    measured = share(rows)
    if measured["turns"] == 0:
        return EXIT_UNRUNNABLE, {
            "error": "No user-attributed turns reached the stream; nothing was measured.",
            "rows_collected": len(rows),
            "refused": refused,
            "failures": failures,
        }
    baseline = baseline_cost(rates_from(settings))
    if baseline <= 0:
        # Checked before dividing rather than after: the turns are already paid for by
        # now, and a crash here would discard the stream they produced.
        return EXIT_UNRUNNABLE, {
            "error": "The configured prices make one credit cost nothing, so no coefficient "
            "can be expressed in credits.",
            "rows_collected": len(rows),
            "auxiliary_cost_usd": str(measured["auxiliary_cost_usd"]),
            "failures": failures,
        }
    configured = Decimal(str(settings.credit_weight_auxiliary))
    per_turn = [value / baseline for value in measured["auxiliary_cost_per_turn"]]
    coefficient = measured["auxiliary_cost_usd"] / Decimal(measured["turns"]) / baseline
    spread = [float(value) for value in per_turn]
    payload: dict[str, Any] = {
        "item": "§33.1 item 2 — w_aux, the auxiliary overhead coefficient",
        "stream": "§25.2's cost events, collected in-process over Tinybird's Events API contract",
        "turns_requested": len(pairs),
        "by_language": {
            language: sum(1 for pair in pairs if pair.language == language)
            for language in gold_set.LANGUAGES
        },
        "turns_measured": measured["turns"],
        "rows_collected": len(rows),
        "rows_refused": refused,
        "auxiliary_calls": measured["auxiliary_calls"],
        "auxiliary_calls_per_turn": round(measured["auxiliary_calls"] / measured["turns"], 3),
        "auxiliary_cost_usd": str(measured["auxiliary_cost_usd"]),
        "primary_cost_usd": str(measured["primary_cost_usd"]),
        "by_purpose": measured["by_purpose"],
        "one_credit_usd": str(baseline),
        "configured_w_aux": str(configured),
        "measured_w_aux": str(coefficient.quantize(QUANTUM)),
        "divergence": str((coefficient - configured).quantize(QUANTUM)),
        "w_aux_by_purpose": contributions(measured["by_purpose"], measured["turns"], baseline),
        "per_turn_w_aux": {
            "median": round(statistics.median(spread), 4),
            # `statistics.quantiles` rather than an index into the sorted list: flooring an
            # index put the 90th percentile *below* the median on a two-turn run.
            "p90": round(statistics.quantiles(spread, n=10)[-1], 4)
            if len(spread) > 1
            else round(spread[0], 4),
            "max": round(max(spread), 4),
            "stdev": round(statistics.stdev(spread), 4) if len(spread) > 1 else 0.0,
        },
        "purposes_counted": sorted(AUXILIARY),
        "rates_per_million": {
            "input": str(settings.inference_input_price_per_million),
            "cached_input": str(settings.inference_cached_input_price_per_million),
            "output": str(settings.inference_output_price_per_million),
        },
        "traffic_caveat": (
            "Every turn is a gold-set academic question in a fresh thread, so each walks "
            "retrieval and is titled. That is the heavy end of what w_aux covers: a "
            "follow-up in a long thread carries no title call and may trigger compaction "
            "instead. Re-measure from §25.2's production stream (tools.ledger --report w-aux) "
            "once real traffic exists."
        ),
        "failures": failures,
    }
    return (EXIT_INCOMPLETE if failures else EXIT_OK), payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aux_overhead", description="§33.1 item 2's w_aux measurement over real turns."
    )
    parser.add_argument("--gold", type=Path, default=None)
    parser.add_argument("--turns", type=int, default=40)
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)
    status, payload = asyncio.run(run(directory, turns=arguments.turns))
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if arguments.out is not None:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
