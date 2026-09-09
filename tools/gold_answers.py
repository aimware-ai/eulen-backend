"""§32.45's generation pass: the answers Tier 2 judges (§10.13, §33.1).

```
uv run python -m tools.gold_answers
```

**Tier 2 judges answers, and nothing in this repository produced any.**
`tools/retrieval_eval.py --tier 2` refuses to run without `answers.jsonl` and says so;
this is the pass that writes it. Without it the Arabic judge cannot be validated either,
because an agreement rate needs a sample both a judge and a human have scored, and there
was nothing for either of them to read.

**It drives the shipping turn path rather than reimplementing it.** `TurnRunner.prepare`
and `TurnRunner.run` are the same two calls `chat/router.py` makes for a live request —
the same classifier, the same descent through §10.1.1's hierarchy, the same assembler,
the same §10.12 citation enforcement, the same metered reservation. The invocation is a
loop instead of an HTTP request; everything downstream of it is the product.

**What is observed, and why observation rather than reimplementation.** Tier 2 needs the
passages that actually reached region B, and `run` does not return them — it yields
stream events. `RecordingRunner` overrides `ground` and `assemble` to call `super()` and
keep what the real implementations returned. Nothing is recomputed and no second
retrieval is issued: a passage recorded here is a passage the assembler used, because it
is the same object. Re-running retrieval afterwards to "find out what was retrieved"
would be the evaluation-only pipeline this deliberately is not.

**Region B is a prefix of the ranked passages, and the prefix is what gets recorded.**
`assemble` renders `grounding.passages[:count]` for the count that fit the budget, and
reports the remainder as `dropped_passages`. The contexts written here are exactly that
prefix — writing all of them would credit the judge with material the model never saw.

**Each pair is asked by a student in its own silo.** §10.5's boost is additive rather
than a filter, so an unscoped user would still retrieve a scoped document — just ranked
below where a real student in that silo would see it. `tier1.score` builds its silo from
the pair's own `university`/`major` for the same reason, and the users here are created
per distinct scope to match.

**A scratch database, dropped afterwards**, for the reason `tools/retrieval_eval.py`
gives: a harness run must never touch a developer's working data, and building the schema
from nothing keeps `alembic upgrade` against an empty database a tested path.

**Its spend is ordinary product spend, not §18.9 Group D.** These are real turns by a
real account against real buckets — `MeteredInference.turn` reserves and settles exactly
as it does for a student. Tagging them as development spend would mean inventing a second
meaning for a row the metered path already writes correctly.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Any, Final

import httpx2
from sqlalchemy.ext.asyncio import create_async_engine

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.analytics.tinybird import build_cost_ledger_stream
from eulen.chat import service as chat_service
from eulen.chat.streaming import EventKind, GenerationStream
from eulen.chat.turn import Prepared, TurnRunner
from eulen.data.engine import Database, normalise_database_url
from eulen.data.redis import RedisConnection
from eulen.inference import context as assembly
from eulen.inference.runtime import build_inference_runtime
from eulen.knowledge import retrieval
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.evaluation import tier1
from eulen.knowledge.evaluation.gold import GoldPair, GoldSet
from eulen.knowledge.runtime import build_knowledge_runtime

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent

EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2
"""Three outcomes, matching `tools/retrieval_eval.py`'s.

A pair that failed to answer is a hole in the evidence and the run says so; an
unconfigured provider is a broken harness, which is a different problem.
"""

ANSWERS_FILE: Final = "answers.jsonl"

EVAL_EMAIL_DOMAIN: Final = "gold.eval.invalid"
"""`.invalid` is reserved by RFC 2606 and can never be delivered to.

These accounts exist for the length of one scratch database, but an address that could
collide with a real person's is not worth the saving.
"""


class RecordingRunner(TurnRunner):
    """The production runner, keeping what its own two hooks returned.

    A subclass rather than a wrapper because `run` calls `self.ground` and `self.assemble`
    internally: overriding them is what puts the recording on the path the turn actually
    takes, and delegating to `super()` is what keeps the behaviour the product's.

    Per-turn state on a shared object is normally the bug `TurnRunner`'s own docstring
    warns about — it holds none so two replicas can serve each other's reattachments.
    That reasoning does not apply here and the constraint is enforced instead: this driver
    runs one turn at a time against one runner, and `take` clears what it returns so a
    second read cannot silently report the previous turn's passages.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._grounding: retrieval.Grounding | None = None
        self._assembly: assembly.Assembly | None = None

    async def ground(self, prepared: Prepared, decision: Any) -> retrieval.Grounding:
        grounding = await super().ground(prepared, decision)
        self._grounding = grounding
        return grounding

    def assemble(self, prepared: Prepared, grounding: retrieval.Grounding) -> assembly.Assembly:
        assembled = super().assemble(prepared, grounding)
        self._assembly = assembled
        return assembled

    def consultation(self) -> tuple[tuple[str, str, int], ...]:
        """Per-rung `(source, state, passages)` for the turn just run — run evidence.

        Not written into `answers.jsonl`, whose shape is `tier2.Sample`'s. It is reported
        in the run summary so a run that grounded nothing says which rung declined and
        why, rather than leaving that to be guessed at afterwards.
        """
        grounding = self._grounding
        if grounding is None:
            return ()
        return tuple(
            (outcome.source.value, outcome.state.value, len(outcome.passages))
            for outcome in grounding.consultation.outcomes
        )

    def take(self) -> tuple[str, ...]:
        """The passage texts that reached region B, clearing the recording.

        The slice is `len(passages) - dropped_passages`, which is the count `assemble`
        rendered — see this module's docstring for why the dropped tail is excluded.
        """
        grounding, assembled = self._grounding, self._assembly
        self._grounding, self._assembly = None, None
        if grounding is None or assembled is None or not grounding.needed:
            return ()
        included = max(len(grounding.passages) - assembled.dropped_passages, 0)
        return tuple(passage.text for passage in grounding.passages[:included])


def _database_name() -> str:
    return f"eulen_answers_{uuid.uuid4().hex}"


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


def _scope_key(pair: GoldPair) -> Scope:
    return (pair.university, pair.major)


Scope = tuple[str | None, str | None]


async def _students(database: Database, gold: GoldSet) -> dict[Scope, uuid.UUID]:
    """One account per distinct silo the pairs name, each on Escape.

    **Escape rather than Idle**, because Idle's 5-hour window holds fewer credits than
    this run spends and a bucket that hard-blocks halfway through would leave the evidence
    half-written. That is the entitlement a student running these turns would need, not a
    bypass: the reservation, the settlement and the ledger row are the ordinary ones.

    **The row is written directly rather than through `subscriptions.transition`.** Every
    `TransitionReason` names something that did not happen here — no checkout completed,
    no seat was redeemed — and `transition` would additionally raise a Track A event about
    a plan change nobody made. A false audit row is not worth the convenience of a helper.
    """
    scopes = {_scope_key(pair) for pair in gold.pairs}
    ordered = sorted(scopes, key=lambda item: (item[0] or "", item[1] or ""))
    students: dict[Scope, uuid.UUID] = {}
    async with database.session() as session:
        for index, (university, major) in enumerate(ordered):
            user = User(
                email=f"gold-{index}@{EVAL_EMAIL_DOMAIN}",
                university_id=tier1.scope_id(university),
                major_id=tier1.scope_id(major),
            )
            session.add(user)
            await session.flush()
            session.add(
                Subscription(user_id=user.id, tier=Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
            )
            await session.flush()
            students[(university, major)] = user.id
    return students


async def _answer(
    runner: RecordingRunner,
    database: Database,
    *,
    user_id: uuid.UUID,
    subscription: Subscription,
    pair: GoldPair,
) -> tuple[str, tuple[str, ...], tuple[tuple[str, str, int], ...]]:
    """One pair through the production turn path.

    A thread of its own per pair, because a shared thread would put every previous answer
    into region C and make each question's context depend on the order the set happens to
    be in.

    **The thread is committed before `prepare` is called**, not merely flushed: `prepare`
    opens its own session to write the two messages, and an uncommitted thread is not
    visible from it — the foreign key is what says so.
    """
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            raise RuntimeError(f"the evaluation account for pair {pair.id} is missing")
        thread = await chat_service.create_thread(session, user_id)
        session.expunge(user)
        session.expunge(thread)

    prepared = await runner.prepare(
        user=user,
        thread=thread,
        content=pair.query,
        university=pair.university,
        major=pair.major,
        parent=None,
        idempotency_key=None,
    )

    answer: list[str] = []
    error: str | None = None
    async for event in runner.run(prepared, subscription):
        if event.kind is EventKind.DELTA:
            answer.append(str(event.data.get("text", "")))
        elif event.kind is EventKind.ERROR:
            error = str(event.data.get("code", "unknown"))
    if error is not None:
        raise RuntimeError(f"the turn for pair {pair.id} failed: {error}")
    consulted = runner.consultation()
    return "".join(answer), runner.take(), consulted


def _already_answered(path: Path) -> set[str]:
    """Pair ids already in `answers.jsonl`.

    Read rather than assumed, because `--resume` has to be exact: re-answering a pair would
    cost a second real turn and leave two rows under one id, and skipping one that is
    missing would leave a hole the judge silently scores over.
    """
    if not path.exists():
        return set()
    return {
        str(json.loads(line)["pair_id"])
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


async def generate(
    directory: Path,
    *,
    limit: int | None,
    languages: tuple[str, ...],
    append: bool,
    resume: bool,
) -> tuple[int, dict[str, Any]]:
    """Answer every gold pair through the shipping path and write `answers.jsonl`."""
    gold = gold_set.load(directory)
    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        return EXIT_UNRUNNABLE, {
            "error": "The inference provider is not configured, so no answer can be generated."
        }
    if settings.database_url is None:
        return EXIT_UNRUNNABLE, {"error": "DATABASE_URL is not set, so there is nowhere to run."}

    admin_url, connect_args = normalise_database_url(settings.database_url)
    name = _database_name()
    path = directory / ANSWERS_FILE
    done = _already_answered(path) if resume else set()
    selected = tuple(
        pair for pair in gold.pairs if pair.language in languages and pair.id not in done
    )
    pairs = selected if limit is None else selected[:limit]

    written: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    rungs: dict[str, int] = {}
    contributed: dict[str, int] = {}

    # Truncated up front so a repeated run cannot leave yesterday's answers interleaved
    # with today's under the same pair ids. `--append` is the deliberate exception: the
    # set is large enough that building it one language at a time is worth supporting, and
    # the two passes write disjoint pair ids.
    if not (append or resume) or not path.exists():
        path.write_text("", encoding="utf-8")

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
                async with database.session() as session:
                    await tier1.load_corpus(session, gold)
                students = await _students(database, gold)

                from eulen.chat.runtime import build_embedder

                runner = RecordingRunner(
                    database=database,
                    metered=inference.metered,
                    stream=GenerationStream(redis),
                    knowledge=knowledge,
                    context_budget=scratch.context_budget_tokens,
                    attachment_byte_budget=scratch.inference_attachment_byte_budget,
                    embed=build_embedder(scratch, inference),
                )

                for pair in pairs:
                    user_id = students[_scope_key(pair)]
                    async with database.session() as session:
                        subscription = await resolve_subscription(session, user_id)
                        session.expunge(subscription)
                    try:
                        answer, contexts, consulted = await _answer(
                            runner,
                            database,
                            user_id=user_id,
                            subscription=subscription,
                            pair=pair,
                        )
                    except Exception as failure:
                        failures.append({"pair_id": pair.id, "error": repr(failure)})
                        continue
                    for source, state, count in consulted:
                        key = f"{source}:{state}"
                        rungs[key] = rungs.get(key, 0) + 1
                        contributed[source] = contributed.get(source, 0) + count
                    row = {
                        "pair_id": pair.id,
                        "language": pair.language,
                        "question": pair.query,
                        "answer": answer,
                        "retrieved_contexts": list(contexts),
                        "reference": pair.supporting_quote,
                    }
                    written.append(row)
                    # Appended as it is produced rather than written once at the end: this
                    # run costs hours of real provider calls, and a crash at pair 200
                    # that discarded 199 answers would be paid for twice.
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            finally:
                await database.dispose()
                await redis.close()
    finally:
        await _drop_scratch(admin_url, connect_args, name)

    # Nothing is written here. Every row was appended as it was produced (see the loop
    # above), and a final rewrite from `written` would discard whatever --append or
    # --resume was preserving — which is exactly what it did, silently, until a resumed
    # run came back holding only its own 25 rows.

    per_language: dict[str, int] = {}
    for row in written:
        language = str(row["language"])
        per_language[language] = per_language.get(language, 0) + 1
    payload: dict[str, Any] = {
        "wrote": str(path),
        "answered": len(written),
        "requested": len(pairs),
        "resumed_from": len(done),
        "per_language": per_language,
        "grounded": sum(1 for row in written if row["retrieved_contexts"]),
        "descent_timeout_seconds": settings.retrieval_descent_timeout_seconds,
        "relevance_floor": settings.retrieval_relevance_floor,
        "embedding_model": settings.embedding_model,
        "inference_model": settings.inference_model,
        "rung_states": dict(sorted(rungs.items())),
        "passages_by_rung": dict(sorted(contributed.items())),
        "failures": failures,
    }
    return (EXIT_INCOMPLETE if failures else EXIT_OK), payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gold_answers", description="§32.45's generation pass over the gold set."
    )
    parser.add_argument("--gold", type=Path, default=None)
    parser.add_argument(
        "--language",
        action="append",
        choices=list(gold_set.LANGUAGES),
        help="Answer only this language. Repeatable. Defaults to both.",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Answer only the first N pairs, in set order."
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="Add to answers.jsonl instead of replacing it, for building the set in passes.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip pairs answers.jsonl already holds and keep what is there. Implies --append.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)
    status, payload = asyncio.run(
        generate(
            directory,
            limit=arguments.limit,
            languages=tuple(arguments.language or gold_set.LANGUAGES),
            append=arguments.append,
            resume=arguments.resume,
        )
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
