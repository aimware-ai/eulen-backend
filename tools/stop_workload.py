"""Receipt-metered paired development runs through production Deep Research.

Run only in scoped GitHub Actions with an explicitly approved provider cap. This
pilot uses the existing development corpus, never held-out acceptance questions.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, override

import httpx
import httpx2
from sqlalchemy import select
from sqlalchemy.orm import class_mapper

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.activity import Activity
from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream
from eulen.accounts.ledger import CallPurpose, ComputePurpose, Purpose
from eulen.accounts.metering import CreditLedgerEntry, LedgerLine
from eulen.accounts.models import Language, User
from eulen.accounts.pricing.catalog import ModelKey, default_catalog
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import deep_research
from eulen.agent.models import DeepResearchRun, DeepResearchStatus
from eulen.chat import service as chat_service
from eulen.chat.models import Message
from eulen.chat.runtime import build_embedder
from eulen.chat.streaming import GenerationStream, NotificationStream, ThreadActivity
from eulen.data.engine import Database
from eulen.inference.runtime import build_inference_runtime
from eulen.inference.visual_embedding import served_by
from eulen.knowledge import corpus
from eulen.knowledge.models import EMBEDDING_DIMENSIONS, CorpusChunk
from eulen.knowledge.runtime import build_knowledge_runtime
from tools import spend as development_spend
from tools import stop_calibration
from tools.evaluation import gold as gold_set
from tools.evaluation import tier1
from tools.paths import REPOSITORY_ROOT, text_sha256
from tools.scratch import ScratchDatabase, harness_redis
from tools.spend import DevelopmentSpend, Usage
from tools.stop_evidence import journal, prior_spend, require_commit, require_evaluation_route

CHAT = "deepseek-flash"
EMBEDDING = "qwen/qwen3-embedding-4b"
RERANKER = "cohere/rerank-5-fast"
VISUAL = "cohere/embed-5-fast"
VISUAL_CONTEXT = 128000
"""Each model's context as its provider declares it (`eval/launch/deepseek_pricing.json`,
`eval/launch/openrouter_pricing.json`). The models replaced the retired provider's on
2026-11-07, so this evaluation's earlier registration and evidence describe the previous
models; a paid run on these needs a new registration."""
REFUSED_BEFORE_ANY_WORK = 400
"""DeepSeek's answer to a request it will not run, such as a `response_format` it has paused."""
ACTIVITY = Activity.RETRIEVAL_EVAL_TIER2
"""The register activity this evaluation's provider spend is filed under: the same §18.9
Group D member the blinded judges and stopping embeddings already file under."""
CONTEXTS = {CHAT: 1048576, EMBEDDING: 32768, RERANKER: 32768}


def _provider(model: str) -> str:
    """The account that bills `model`: DeepSeek for the chat model, the gateway for the rest."""
    return "deepseek" if model == CHAT else "openrouter"


def ledger_record(row: CreditLedgerEntry | LedgerLine) -> dict[str, str]:
    """Export mapped attributes, including those whose SQL column names differ."""
    return {
        attribute.key: str(getattr(row, attribute.key))
        for attribute in class_mapper(type(row)).column_attrs
    }


class RecordedLedger(CostLedgerStream):
    def __init__(self, client: httpx2.AsyncClient, receipts: Receipts) -> None:
        super().__init__(client, api_url=None, token=None, datasource="eulen_cost_ledger")
        self.receipts = receipts

    @override
    async def record(self, *events: CostEvent) -> bool:
        for event in events:
            journal(
                self.receipts.path,
                {
                    "event": "cost_ledger",
                    "phase": self.receipts.phase,
                    "row": event.as_row(),
                    "destination": "local durable evaluation journal",
                    "published_to_analytics": False,
                },
            )
        return False


@dataclass(frozen=True)
class Held:
    identifier: str
    model: str
    input_cap: int
    output_cap: int
    bound: Decimal
    started: datetime
    clock: float


class Receipts:
    """Observe both real HTTP clients, holding every attempt before it leaves.

    Unknown or failed requests retain the full registered bound across retries and
    reruns. Only provider-returned usage can release a bound. No headers are saved.
    """

    def __init__(
        self,
        path: Path,
        cap: Decimal,
        priors: list[Path],
        vectors: Path | None = None,
        *,
        visual_only: bool = False,
    ) -> None:
        if not cap.is_finite() or cap <= 0 or path.exists():
            raise ValueError("A finite approved cap and a fresh journal are required.")
        self.path = path
        self.vectors = vectors or path.with_suffix(".vectors.jsonl")
        if self.vectors.exists():
            raise ValueError("The raw vector archive must also be fresh.")
        self.vectors.parent.mkdir(parents=True, exist_ok=True)
        self.cap = cap
        self.reserved = prior_spend(priors)
        if self.reserved > cap:
            raise ValueError("Earlier attempts already exceed the approved cap.")
        self.lock = asyncio.Lock()
        self.phase = "setup"
        self.contexts = {VISUAL: VISUAL_CONTEXT} if visual_only else CONTEXTS
        self.calls: dict[str, Held] = {}
        self.spend: DevelopmentSpend | None = None
        """Files each priced receipt in §18.9's register. Attached once the run opens an
        unhooked client for it; the receipt hooks must never observe the register's own
        traffic."""
        path.parent.mkdir(parents=True, exist_ok=True)

    async def request(self, request: Any) -> None:
        route = request.url
        if (
            route.scheme != "https"
            or route.host not in ("api.deepseek.com", "openrouter.ai")
            or route.port not in (None, 443)
            or route.query
            or route.fragment
        ):
            raise ValueError("The pilot may call only its registered provider routes.")
        body = json.loads(request.content)
        if body.get("stream") or body.get("service_tier") not in (None, "default", "standard"):
            raise ValueError("The pilot requires standard nonstreaming receipts.")
        if route.host == "api.deepseek.com" and route.path == "/chat/completions":
            model, count = body["model"], 1
            output = body["max_tokens"]
            if model != CHAT or type(output) is not int or not 0 < output <= CONTEXTS[CHAT]:
                raise ValueError("An unregistered generation request cannot spend.")
        elif route.host == "openrouter.ai" and route.path == "/api/v1/embeddings":
            model, output = body["model"], 0
            count = len(body["input"]) if isinstance(body["input"], list) else 1
            if model not in (EMBEDDING, VISUAL) or count <= 0:
                raise ValueError("An unregistered embedding request cannot spend.")
        elif route.host == "openrouter.ai" and route.path == "/api/v1/rerank":
            model, output = body["model"], 0
            if model != RERANKER:
                raise ValueError("An unregistered reranking request cannot spend.")
            count = len(body["documents"])
            if count <= 0:
                raise ValueError("Empty reranking is not a registered request.")
        else:
            raise ValueError("An unregistered provider endpoint cannot spend.")
        if model not in self.contexts:
            raise ValueError("The model is outside this evaluation's registered scope.")
        started = datetime.now(UTC)
        price = default_catalog().model_price(
            ModelKey(_provider(model), model, "standard"), started
        )
        input_cap = self.contexts[model] * count
        bound = price.cost_usd(input_tokens=input_cap, output_tokens=output)
        async with self.lock:
            if self.reserved + bound > self.cap:
                raise ValueError("The approved aggregate pilot budget cannot hold this call.")
            identifier = uuid.uuid4().hex
            self.reserved += bound
            held = Held(identifier, model, input_cap, output, bound, started, time.perf_counter())
            self.calls[identifier] = held
            request.extensions["stop_receipt_id"] = identifier
            journal(
                self.path,
                {
                    "event": "intent",
                    "id": identifier,
                    "phase": self.phase,
                    "started": started.isoformat(),
                    "bound_usd": str(bound),
                    "request": body,
                    "route": route.path,
                },
            )

    async def response(self, response: Any) -> None:
        held = self.calls[response.request.extensions["stop_receipt_id"]]
        await response.aread()
        try:
            body = response.json()
        except ValueError:
            body = None
        # Embeddings are retained by the corpus write path; save their digest here,
        # while retaining full generation content needed to audit tools and synthesis.
        recorded = body
        if held.model in (EMBEDDING, VISUAL) and isinstance(body, dict):
            journal(self.vectors, {"id": held.identifier, "response": body})
            recorded = {
                **{key: value for key, value in body.items() if key != "data"},
                "vectors_sha256": hashlib.sha256(json.dumps(body.get("data")).encode()).hexdigest(),
            }
        journal(
            self.path,
            {
                "event": "receipt",
                "id": held.identifier,
                "phase": self.phase,
                "status": response.status_code,
                "finished": datetime.now(UTC).isoformat(),
                "latency_seconds": time.perf_counter() - held.clock,
                "response": recorded,
            },
        )
        try:
            prompt: Any
            cached: Any
            output: Any
            if not isinstance(body, dict):
                raise ValueError("No JSON usage receipt.")
            if held.model == RERANKER:
                usage = body.get("usage")
                prompt = usage.get("total_tokens") if isinstance(usage, dict) else None
                cached, output = 0, 0
            else:
                if not served_by(held.model, body.get("model")):
                    raise ValueError("The returned model differs from the registration.")
                usage = body.get("usage")
                if not isinstance(usage, dict):
                    raise ValueError("No usage block.")
                prompt = usage.get("prompt_tokens")
                details = usage.get("prompt_tokens_details") or {}
                cached = details.get("cached_tokens", 0)
                output = usage.get("completion_tokens") if held.model == CHAT else 0
            if any(type(value) is not int or value < 0 for value in (prompt, cached, output)):
                raise ValueError("Usage must be nonnegative integer provider counts.")
            if cached > prompt or prompt > held.input_cap or output > held.output_cap:
                raise ValueError("Usage exceeds the registered request bounds.")
            price = default_catalog().model_price(
                ModelKey(_provider(held.model), held.model, "standard"), held.started
            )
            usd = price.cost_usd(
                input_tokens=prompt - cached, cached_input_tokens=cached, output_tokens=output
            )
        except (ValueError, AttributeError) as error:
            if response.status_code == REFUSED_BEFORE_ANY_WORK:
                # An invalid request is rejected before any model runs: it cost nothing, and
                # keeping its bound would exhaust a budget on calls that were never made.
                async with self.lock:
                    self.reserved -= held.bound
                journal(self.path, {"event": "refused_call", "id": held.identifier})
                return
            reason = (
                str(error)
                if response.status_code < 400
                else f"HTTP {response.status_code} without a usage receipt; the bound is retained."
            )
            journal(
                self.path,
                {"event": "unverified_call", "id": held.identifier, "reason": reason},
            )
            if response.status_code < 400:
                raise ValueError(
                    "Successful provider work without valid usage is unverified."
                ) from error
            return
        async with self.lock:
            journal(
                self.path,
                {
                    "event": "priced",
                    "id": held.identifier,
                    "phase": self.phase,
                    "catalogued_usd": str(usd),
                    "price_version": price.version,
                    "model": held.model,
                    "usage": {
                        "input_tokens": prompt - cached,
                        "cached_input_tokens": cached,
                        "output_tokens": output,
                    },
                },
            )
            self.reserved -= held.bound - usd
        if self.spend is not None:
            purpose: CallPurpose = (
                Purpose.CHAT
                if held.model == CHAT
                else ComputePurpose.RERANKING
                if held.model == RERANKER
                else ComputePurpose.EMBEDDING
            )
            filed = await self.spend.record(
                Usage(
                    input_tokens=prompt - cached, cached_input_tokens=cached, output_tokens=output
                ),
                purpose=purpose,
                at=held.started,
                model=held.model,
            )
            journal(
                self.path,
                {
                    "event": "registered",
                    "id": held.identifier,
                    "activity": ACTIVITY.value,
                    "reached_stream": filed,
                },
            )


def registered_cases(*, every_case: bool = False) -> list[stop_calibration.CuratedCase]:
    _, cases = stop_calibration.load_cases(REPOSITORY_ROOT / "eval" / "stop" / "v1")
    if every_case:
        return list(cases)
    # Fixed development pilot with two questions per language; no independence claim.
    identifiers = {"en-stop-001", "ar-stop-001", "en-stop-002", "ar-stop-002"}
    selected = [case for case in cases if case.id in identifiers]
    if {case.id for case in selected} != identifiers:
        raise ValueError("The registered pilot questions must all exist.")
    return selected


def corpus_digest() -> str:
    path = gold_set.default_directory(REPOSITORY_ROOT) / gold_set.CORPUS_FILE
    return text_sha256(path)


async def run(
    path: Path,
    cap: Decimal,
    priors: list[Path],
    seed: int,
    sha: str,
    *,
    every_case: bool = False,
    arms: tuple[str, ...] = ("candidate", "baseline"),
) -> None:
    require_commit(sha)
    settings = load_settings(Environment.LOCAL)
    require_evaluation_route(settings)
    if (
        settings.inference_model != CHAT
        or settings.embedding_model != EMBEDDING
        or settings.retrieval_reranker_model != RERANKER
        or settings.model_gateway_base_url != "https://openrouter.ai/api/v1"
        or settings.database_url is None
    ):
        raise ValueError("The workload must match its registered production models and route.")
    receipts = Receipts(path, cap, priors, Path(".stopping-workload-pool/vectors.jsonl"))
    gold, _ = stop_calibration.load_cases(REPOSITORY_ROOT / "eval" / "stop" / "v1")
    pairs = [(case, arm) for case in registered_cases(every_case=every_case) for arm in arms]
    random.Random(seed).shuffle(pairs)
    journal(
        path,
        {
            "event": "registration",
            "validity": (
                f"Development only; {len(pairs)} runs, independence unreviewed; "
                "no acceptance claim."
            ),
            "sha": sha,
            "provider_cap_usd": str(cap),
            "previous_attempts_usd": str(receipts.reserved),
            "seed": seed,
            "order": [(case.id, arm) for case, arm in pairs],
            "settings": {
                "models": CONTEXTS,
                "batch_ceiling": settings.deep_research_batch_ceiling,
                "rung_ceiling": 1,
                "scope": "Controlled development corpus; real indexed retrieval and provider calls",
                "baseline": "Same ceilings and vector retrieval, semantic stopping disabled",
                "research": {
                    key: value
                    for key, value in settings.model_dump(mode="json").items()
                    if key.startswith("deep_research_")
                },
            },
            "corpus_sha256": corpus_digest(),
        },
    )
    scratch = ScratchDatabase(settings.database_url, prefix="eulen_stop")
    await scratch.create()
    try:
        # No shared analytics events or production database rows. The provider's real
        # paid calls and the scratch credit ledger remain independently auditable.
        scoped = settings.model_copy(
            update={
                "database_url": scratch.url,
                "retrieval_rung_ceiling": 1,
                "inference_max_retries": 0,
                "retrieval_reranker_max_retries": 0,
            }
        )
        database, redis = Database(scoped), harness_redis(scoped)
        try:
            async with (
                httpx.AsyncClient(
                    event_hooks={"request": [receipts.request], "response": [receipts.response]}
                ) as sdk_http,
                httpx2.AsyncClient(
                    event_hooks={"request": [receipts.request], "response": [receipts.response]}
                ) as web_http,
                httpx2.AsyncClient() as register_http,
            ):
                receipts.spend = development_spend.recorder(scoped, register_http, ACTIVITY)
                metering = CreditService(
                    scoped,
                    BucketEngine(redis),
                    RecordedLedger(web_http, receipts),
                    database=database,
                    overage_purchasable=False,
                )
                inference = build_inference_runtime(
                    scoped,
                    database,
                    redis,
                    metering,
                    namespace=f"stop-pilot:{uuid.uuid4().hex}",
                    http_client=sdk_http,
                )
                knowledge = build_knowledge_runtime(scoped, database, redis, metering, web_http)
                client = inference.metered.client
                try:
                    async with database.session() as session:
                        await tier1.load_corpus(session, gold)
                    chunks = [chunk for document in gold.documents for chunk in document.chunks]
                    for offset in range(0, len(chunks), 32):
                        batch = chunks[offset : offset + 32]
                        embedded = await inference.gateway.embed(
                            [chunk.text for chunk in batch],
                            model=EMBEDDING,
                            dimensions=EMBEDDING_DIMENSIONS,
                        )
                        await metering.record_platform_call(
                            purpose=ComputePurpose.EMBEDDING,
                            call=embedded.as_model_call(
                                ComputePurpose.EMBEDDING, occurred_at=datetime.now(UTC)
                            ),
                            at=datetime.now(UTC),
                        )
                        async with database.session() as session:
                            for chunk, vector in zip(batch, embedded.vectors, strict=True):
                                row = await session.get(CorpusChunk, chunk.uuid())
                                assert row is not None
                                await corpus.add_embedding(
                                    session, row, model=EMBEDDING, embedding=vector
                                )
                    for case, arm in pairs:
                        receipts.phase = f"{case.id}:{arm}"
                        active = scoped.model_copy(
                            update={"deep_research_stop_semantic": arm == "candidate"}
                        )
                        collaborators = deep_research.RunCollaborators(
                            database=database,
                            client=client,
                            structured=inference.metered.structured,
                            admission=inference.admission,
                            credit_service=metering,
                            knowledge=knowledge,
                            stream=GenerationStream(redis),
                            notifications=NotificationStream(redis),
                            activity=ThreadActivity(redis),
                            settings=active,
                            embed=build_embedder(active, inference),
                        )
                        # The student is committed before the run asks for a hold. An
                        # admission's first phase commits in a transaction of its own
                        # (`credits.reserve`), so a `credit_ledger` row written inside the
                        # caller's transaction cannot see an uncommitted `users` row —
                        # committing first is the order every production caller follows.
                        async with database.session() as session:
                            user = User(
                                email=f"{uuid.uuid4().hex}@stop.eval.invalid",
                                preferred_language=Language(case.language),
                            )
                            session.add(user)
                            await session.flush()
                            subscription = Subscription(
                                user_id=user.id, tier=Tier.MAX, status=SubscriptionStatus.ACTIVE
                            )
                            session.add(subscription)
                            await session.flush()
                            thread = await chat_service.create_thread(session, user.id)
                            user_id, subscription_id, thread_id = (
                                user.id,
                                subscription.id,
                                thread.id,
                            )
                        async with database.session() as session:
                            student = await session.get(User, user_id)
                            plan = await session.get(Subscription, subscription_id)
                            assert student is not None
                            assert plan is not None
                            started, clock = datetime.now(UTC), time.perf_counter()
                            research = await deep_research.start(
                                session,
                                user=student,
                                subscription=plan,
                                thread_id=thread_id,
                                query=case.query,
                                confirmed=True,
                                credit_service=metering,
                                client=client,
                                settings=active,
                            )
                            run_id = research.id
                        admitted_seconds = time.perf_counter() - clock
                        outcome = await deep_research.execute(run_id, collaborators)
                        finished, duration = datetime.now(UTC), time.perf_counter() - clock
                        async with database.session() as session:
                            result = await session.get(DeepResearchRun, run_id)
                            assert result is not None
                            message = (
                                await session.get(Message, result.message_id)
                                if result.message_id
                                else None
                            )
                            ledger = (
                                await session.execute(
                                    select(CreditLedgerEntry).where(
                                        CreditLedgerEntry.reservation_id == result.reservation_id
                                    )
                                )
                            ).scalar_one()
                            lines = (
                                (
                                    await session.execute(
                                        select(LedgerLine).where(
                                            LedgerLine.reservation_id == result.reservation_id
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            journal(
                                path,
                                {
                                    "event": "run",
                                    "case": case.id,
                                    "arm": arm,
                                    "started": started.isoformat(),
                                    "finished": finished.isoformat(),
                                    "latency_seconds": duration,
                                    "admission_seconds": admitted_seconds,
                                    "outcome": outcome.status,
                                    "status": result.status.value,
                                    "checkpoint": result.checkpoint,
                                    "report": message.content if message else None,
                                    "ledger": ledger_record(ledger),
                                    "lines": [ledger_record(line) for line in lines],
                                },
                            )
                            if result.status is not DeepResearchStatus.COMPLETED:
                                raise ValueError(
                                    "A failed pilot cannot produce quality or efficiency results."
                                )
                    journal(
                        path,
                        {
                            "event": "complete",
                            "runs": len(pairs),
                            "accounted_usd": str(receipts.reserved),
                        },
                    )
                finally:
                    if hasattr(knowledge.reranker, "aclose"):
                        await knowledge.reranker.aclose()
                    await client.aclose()
        finally:
            await database.dispose()
            await redis.close()
    finally:
        await scratch.drop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget-usd", type=Decimal, required=True)
    parser.add_argument("--prior-journal", type=Path, action="append", default=[])
    parser.add_argument("--seed", type=int, default=20261014)
    parser.add_argument(
        "--sha", required=True, help="The commit measured; the workflow passes $GITHUB_SHA."
    )
    parser.add_argument("--every-case", action="store_true", help="Every curated question.")
    parser.add_argument(
        "--arms", default="candidate,baseline", help="Comma-separated arms to run per question."
    )
    args = parser.parse_args()
    asyncio.run(
        run(
            args.out,
            args.budget_usd,
            args.prior_journal,
            args.seed,
            args.sha,
            every_case=args.every_case,
            arms=tuple(arm.strip() for arm in args.arms.split(",")),
        )
    )


if __name__ == "__main__":
    main()
