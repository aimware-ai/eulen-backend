"""The memory layer's engineering parameters, measured and decided (B6, §11.5, §10.13).

```
uv run python -m tools.memory_eval measure --embeddings --lexemes --latency --extraction tune
uv run python -m tools.memory_eval measure --extraction holdout --arms P0-recent,P0-similar
uv run python -m tools.memory_eval report            # derive the decision record
uv run python -m tools.memory_eval report --check    # prove the committed record derives
```

**Two halves, and only one of them spends.** `measure` is the live half: it embeds the memory
gold set with each candidate model, lexes it with Postgres's own text-search configurations,
times the production memory functions against a real database, and puts the extraction
cases to the production judge. Everything it learns is written under
`eval/memory/v1/evidence/`. `report` is the deterministic half: it reads only that evidence
and the gold set, applies the rules `eval/memory/PREREGISTRATION.md` fixed before any of it
existed, and writes `eval/launch/memory_parameters.json`. `report --check` re-derives the
record and fails when the committed bytes differ, so a decision cannot drift from the
evidence it cites.

**The judge is called the way production calls it** (`chat/jobs.extract_memory`): the case's
turns as wire history, the student's message, and `lifecycle.instruction_message` as one
trailing user message, at `purpose = memory_lifecycle` on the internal effort, validated into
`MemoryJudgement` through §9.6's structured stack on the deployment's model. A call is scored
on what `lifecycle.apply` would do with its answer, which is what the student would get.

**The spend is §18.9 Group D under `activity = retrieval_eval_tier2`** (§32.72): this is
§10.13's harness measuring the memory arm, and it spends where Tier 2 spends. A model the
price catalog carries is recorded through `tools/spend.py`'s recorder; an embedding candidate
it does not carry — catalog entries are added the day a model is adopted
(`eval/launch/price_catalog_evidence.json`) — is priced from the provider's own models API,
read during the run and kept in the evidence beside the tokens it prices.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import heapq
import json
import math
import random
import statistics
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from sqlalchemy import func, select, text

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import User
from eulen.accounts.pricing.catalog import UnpricedModelError
from eulen.analytics.activity import Activity
from eulen.data.engine import Database
from eulen.inference import context
from eulen.inference.client import InferenceError, InferenceRequest
from eulen.inference.reasoning import effort_for
from eulen.inference.runtime import build_inference_client
from eulen.inference.structured import StructuredOutput, StructuredOutputError
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import text as text_tools
from eulen.knowledge.evaluation import memory as gold_set
from eulen.knowledge.evaluation.memory import (
    REFERENCE_INSTANT,
    SEED,
    Case,
    Fact,
    MemoryGold,
    Query,
)
from eulen.memory import lifecycle, service
from eulen.memory.lifecycle import MemoryAction
from eulen.memory.models import (
    EMBEDDING_DIMENSIONS,
    MemoryAnchor,
    MemoryCategory,
    MemoryStatus,
    UserMemory,
)
from tools import clients
from tools.free_stack_stats import BOOTSTRAP, Paired, holm, paired_bootstrap, quantile_interval
from tools.paths import REPOSITORY_ROOT
from tools.scratch import ScratchDatabase
from tools.spend import DevelopmentSpend, recorder
from tools.spend import Usage as SpendUsage

DIRECTORY: Final = gold_set.default_directory(REPOSITORY_ROOT)
EVIDENCE: Final = DIRECTORY / gold_set.EVIDENCE_DIRECTORY
RECORD: Final = REPOSITORY_ROOT / "eval" / "launch" / "memory_parameters.json"
PREREGISTRATION: Final = "eval/memory/PREREGISTRATION.md"

EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2

ACTIVITY: Final = Activity.RETRIEVAL_EVAL_TIER2


@dataclass(frozen=True, slots=True)
class Candidate:
    """One embedding model, called the way its authors document."""

    model: str
    query_prefix: str = ""
    document_prefix: str = ""


INCUMBENT_MODEL: Final = "BAAI/bge-m3"
CANDIDATES: Final[tuple[Candidate, ...]] = (
    Candidate(INCUMBENT_MODEL),
    Candidate(
        "intfloat/multilingual-e5-large", query_prefix="query: ", document_prefix="passage: "
    ),
    Candidate(
        "Qwen/Qwen3-Embedding-0.6B",
        query_prefix=(
            "Instruct: Given a student's message, retrieve the remembered facts about the "
            "student that are relevant to answering it\nQuery: "
        ),
    ),
)
"""`PREREGISTRATION.md` §4. The query side is every query and every case's message; the
document side is every fact."""

EMBED_BATCH: Final = 32

CEILINGS: Final[tuple[int, ...]] = (50, 100, 200, 400, 800)
TIMED_CALLS: Final = 200
WARMUP_CALLS: Final = 10
LATENCY_BUDGET_MS: Final = 50.0
"""`PREREGISTRATION.md` §7: p95 of `retrieve`, `add` and `make_room` at the ceiling."""

REPETITIONS: Final = 3
CONCURRENCY: Final = 8
SELECTION_SIZE: Final = 200
DECISION_K: Final = 8
CAP_MAX: Final = 20
CAP_TOLERANCE: Final = 0.02
COMPARISON_LIMITS: Final[tuple[int, ...]] = (5, 10, 15, 20, 30, 40)
COMPARISON_TOLERANCE: Final = 0.02
LANGUAGE_MARGIN: Final = -0.02
"""A language's interval may not lie wholly below this (`PREREGISTRATION.md` §4, §5)."""
EXTRACTION_LANGUAGE_MARGIN: Final = -0.05
EXTRACTION_RATE_MARGIN: Final = 0.05
ORDERING_MARGIN: Final = -0.03

WEIGHT_STEPS: Final = 20
"""Weights are twentieths: a 0.05 grid that represents the incumbent's 0.50 / 0.35 / 0.15
exactly, and keys a configuration by integers rather than by floats that print differently."""
HALF_LIVES: Final[tuple[int, ...]] = (14, 30, 60, 120, 240)
PRIORS: Final[tuple[int, ...]] = (0, 1, 2)
"""The preference prior, in tenths."""
KEYWORDS: Final[tuple[str, ...]] = ("whitespace", "lexeme")

PROMPTS: Final[dict[str, str | None]] = {"P0": lifecycle.EXTRACTION_INSTRUCTION, "P1": None}
"""The incumbent instruction, and the one revision Stage A may write (`PREREGISTRATION.md`
§8). `None` until it exists: an arm that names it is refused rather than run on nothing."""
ORDERINGS: Final[tuple[str, ...]] = ("recent", "similar")

_NAMESPACE: Final = uuid.UUID("6f1c3c64-3b5e-4c2a-9a0d-8d1c2b6e7f10")
_STUDENT: Final = uuid.uuid5(_NAMESPACE, "student")
_UNIVERSITY: Final = uuid.uuid5(_NAMESPACE, "university")
_MAJOR: Final = uuid.uuid5(_NAMESPACE, "major")


# --------------------------------------------------------------------- the ranking replica


@dataclass(frozen=True, slots=True)
class Ranking:
    """One ranking configuration (`PREREGISTRATION.md` §5)."""

    keyword: str
    weights: tuple[int, int, int]
    """Keyword, vector and recency weights, in twentieths."""
    half_life_days: int
    prior: int
    """The preference prior, in tenths."""

    @property
    def constrained(self) -> bool:
        return self.weights[0] >= self.weights[1]

    def as_json(self) -> dict[str, Any]:
        return {
            "keyword": self.keyword,
            "keyword_weight": self.weights[0] / WEIGHT_STEPS,
            "vector_weight": self.weights[1] / WEIGHT_STEPS,
            "recency_weight": self.weights[2] / WEIGHT_STEPS,
            "recency_half_life_days": self.half_life_days,
            "preference_prior": self.prior / 10,
        }


def _twentieths(weight: float) -> int:
    scaled = weight * WEIGHT_STEPS
    if abs(scaled - round(scaled)) > 1e-9:
        raise ValueError(f"weight {weight} is not on the 0.05 grid")
    return round(scaled)


def production_ranking() -> Ranking:
    """The configuration the product ranks with today, read from the product's own names."""
    return Ranking(
        keyword="whitespace",
        weights=(
            _twentieths(service.KEYWORD_WEIGHT),
            _twentieths(service.VECTOR_WEIGHT),
            _twentieths(service.RECENCY_WEIGHT),
        ),
        half_life_days=service.RECENCY_HALF_LIFE.days,
        prior=0,
    )


INCUMBENT_RANKING: Final = Ranking(
    keyword="whitespace", weights=(10, 7, 3), half_life_days=30, prior=0
)
"""The configuration B6 found (`PREREGISTRATION.md` §1), fixed here so the comparison does
not move when the product does."""


def grid() -> list[Ranking]:
    """Every configuration in the pre-registered space, constrained or not."""
    configurations: list[Ranking] = []
    for keyword in KEYWORDS:
        for keyword_weight in range(WEIGHT_STEPS + 1):
            for vector_weight in range(WEIGHT_STEPS + 1 - keyword_weight):
                recency_weight = WEIGHT_STEPS - keyword_weight - vector_weight
                if recency_weight < 1:
                    continue
                for half_life in HALF_LIVES:
                    for prior in PRIORS:
                        configurations.append(
                            Ranking(
                                keyword=keyword,
                                weights=(keyword_weight, vector_weight, recency_weight),
                                half_life_days=half_life,
                                prior=prior,
                            )
                        )
    return configurations


def lexeme_score(fact_terms: Sequence[str], query_terms: Sequence[str]) -> float:
    """The share of a fact's lexemes the message carries — the `lexeme` arm."""
    terms = set(fact_terms)
    if not terms:
        return 0.0
    return len(terms & set(query_terms)) / len(terms)


@dataclass(slots=True)
class Prepared:
    """One query against one store, with every arm computed once."""

    query_id: str
    language: str
    fact_ids: list[str]
    labelled: dict[str, int]
    keyword: dict[str, list[float]]
    cosine: list[float] | None
    recency: dict[int, list[float]]
    preference: list[bool]


def prepare(
    query_id: str,
    query_text: str,
    language: str,
    facts: Sequence[Fact],
    labelled: Mapping[str, int],
    vectors: Mapping[str, Sequence[float]] | None,
    lexemes: Mapping[str, Sequence[str]],
) -> Prepared:
    """Compute every arm of every fact for one query, with the product's own functions.

    The whitespace arm is `service._keyword_score`, the cosine `service._cosine` and the
    recency `service._recency_score`'s arithmetic at each half-life, so a configuration the
    product carries ranks here exactly as it ranks there.
    """
    query_terms = lexemes.get(query_id, ())
    query_vector = vectors.get(query_id) if vectors is not None else None
    ages = [REFERENCE_INSTANT - gold_set.updated_at(fact) for fact in facts]
    return Prepared(
        query_id=query_id,
        language=language,
        fact_ids=[fact.id for fact in facts],
        labelled=dict(labelled),
        keyword={
            "whitespace": [service._keyword_score(fact.content, query_text) for fact in facts],
            "lexeme": [lexeme_score(lexemes.get(fact.id, ()), query_terms) for fact in facts],
        },
        cosine=(
            [service._cosine(query_vector, vectors[fact.id]) for fact in facts]
            if query_vector is not None and vectors is not None
            else None
        ),
        recency={
            half_life: [
                math.pow(0.5, max(timedelta(0), age) / timedelta(days=half_life)) for age in ages
            ]
            for half_life in HALF_LIVES
        },
        preference=[fact.category is MemoryCategory.PREFERENCE for fact in facts],
    )


def rank(prepared: Prepared, ranking: Ranking, *, vector: bool, depth: int) -> list[str]:
    """The top `depth` facts under `ranking`, in the product's arithmetic and tie order."""
    keyword = prepared.keyword[ranking.keyword]
    recency = prepared.recency[ranking.half_life_days]
    keyword_weight = ranking.weights[0] / WEIGHT_STEPS
    vector_weight = ranking.weights[1] / WEIGHT_STEPS
    recency_weight = ranking.weights[2] / WEIGHT_STEPS
    prior = ranking.prior / 10
    cosine = prepared.cosine if vector else None
    # Left to right, as `service.retrieve` accumulates: keyword, then recency, then vector.
    if cosine is not None:
        scores = [
            keyword_weight * k + recency_weight * r + vector_weight * c
            for k, r, c in zip(keyword, recency, cosine, strict=True)
        ]
    else:
        scores = [
            keyword_weight * k + recency_weight * r for k, r in zip(keyword, recency, strict=True)
        ]
    if prior:
        scores = [
            score + prior if preferred else score
            for score, preferred in zip(scores, prepared.preference, strict=True)
        ]
    ids = prepared.fact_ids
    order = heapq.nsmallest(depth, range(len(scores)), key=lambda i: (-scores[i], ids[i]))
    return [ids[index] for index in order]


def rank_vector_only(prepared: Prepared, depth: int) -> list[str]:
    if prepared.cosine is None:
        raise ValueError(f"{prepared.query_id} has no vector")
    cosine = prepared.cosine
    order = sorted(
        range(len(cosine)), key=lambda index: (-cosine[index], prepared.fact_ids[index])
    )
    return [prepared.fact_ids[index] for index in order[:depth]]


def prepared_queries(
    gold: MemoryGold,
    queries: Iterable[Query],
    size: int,
    vectors: Mapping[str, Sequence[float]] | None,
    lexemes: Mapping[str, Sequence[str]],
) -> list[Prepared]:
    return [
        prepare(
            query.id,
            query.text,
            query.language,
            gold_set.store(gold, query.persona, size),
            gold_set.grades(gold, query),
            vectors,
            lexemes,
        )
        for query in queries
    ]


# ------------------------------------------------------------------------------ measuring


def _texts(gold: MemoryGold) -> list[tuple[str, str, bool]]:
    """Every text the measurement embeds and lexes: `(id, text, is_query)`."""
    found = [(fact.id, fact.content, False) for fact in gold.facts().values()]
    found += [(query.id, query.text, True) for query in gold.queries]
    found += [(case.id, case.message, True) for case in gold.cases]
    return sorted(found)


def _digest(paths: Iterable[Path]) -> str:
    hasher = hashlib.sha256()
    for path in sorted(paths):
        hasher.update(path.name.encode())
        hasher.update(path.read_bytes())
    return hasher.hexdigest()


def gold_digest() -> str:
    """The content digest of the gold set's three data files."""
    return _digest(
        DIRECTORY / name
        for name in (gold_set.PERSONAS_FILE, gold_set.QUERIES_FILE, gold_set.CASES_FILE)
    )


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def _provider_prices(settings: AppSettings) -> dict[str, Any]:
    """The provider's own per-token rates for the models this run calls (§18.9 Group D)."""
    wanted = {candidate.model for candidate in CANDIDATES} | {settings.inference_model}
    async with clients.web(timeout=60) as http:
        response = await http.get(
            f"{settings.inference_base_url}/models",
            headers={"Authorization": f"Bearer {settings.inference_api_key}"},
        )
        response.raise_for_status()
        listed = response.json().get("data", [])
    return {
        str(entry["id"]): (entry.get("metadata") or {}).get("pricing")
        for entry in listed
        if entry.get("id") in wanted
    }


async def measure_embeddings(
    settings: AppSettings, gold: MemoryGold, spend: DevelopmentSpend
) -> dict[str, Any]:
    """Embed every text with every candidate and record the vectors (`PREREGISTRATION.md` §4)."""
    client = build_inference_client(settings)
    texts = _texts(gold)
    summary: dict[str, Any] = {}
    for candidate in CANDIDATES:
        vectors: dict[str, Sequence[float]] = {}
        tokens = 0
        calls = 0
        priced = True
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start : start + EMBED_BATCH]
            inputs = [
                (candidate.query_prefix if is_query else candidate.document_prefix) + body
                for _, body, is_query in batch
            ]
            embedded = await client.embed(inputs, model=candidate.model)
            for (text_id, _, _), vector in zip(batch, embedded.vectors, strict=True):
                vectors[text_id] = vector
            tokens += embedded.usage.input_tokens
            calls += 1
            if priced:
                try:
                    await spend.record(
                        SpendUsage(input_tokens=embedded.usage.input_tokens),
                        purpose=Purpose.EMBEDDING,
                        model=candidate.model,
                    )
                except UnpricedModelError:
                    priced = False
        dimensions = sorted({len(vector) for vector in vectors.values()})
        if dimensions != [EMBEDDING_DIMENSIONS]:
            raise RuntimeError(f"{candidate.model} returned dimensions {dimensions}")
        gold_set.write_vectors(gold_set.vector_file(DIRECTORY, candidate.model), vectors)
        summary[candidate.model] = {
            "query_prefix": candidate.query_prefix,
            "document_prefix": candidate.document_prefix,
            "texts": len(vectors),
            "calls": calls,
            "input_tokens": tokens,
            "dimensions": EMBEDDING_DIMENSIONS,
            "catalogued": priced,
        }
    return summary


async def measure_lexemes(
    database: Database, gold: MemoryGold, settings: AppSettings
) -> dict[str, Any]:
    """Each text's lexemes under the configuration the corpus's lexical arm would use for it."""
    lexed: dict[str, list[str]] = {}
    configurations: dict[str, str] = {}
    async with database.session() as session:
        for text_id, body, _ in _texts(gold):
            configuration = text_tools.configuration(
                None,
                english=settings.retrieval_text_search_config_en,
                arabic=settings.retrieval_text_search_config_ar,
                sample=body,
            )
            terms = await session.scalar(
                select(func.tsvector_to_array(text_tools.to_tsvector(configuration, body)))
            )
            lexed[text_id] = sorted(str(term) for term in (terms or ()))
            configurations[text_id] = configuration
    return {
        "configurations": {
            "english": settings.retrieval_text_search_config_en,
            "arabic": settings.retrieval_text_search_config_ar,
        },
        "configuration_by_text": dict(sorted(configurations.items())),
        "lexemes": dict(sorted(lexed.items())),
    }


async def _fill(
    database: Database,
    student: uuid.UUID,
    facts: Sequence[Fact],
    vectors: Mapping[str, Sequence[float]],
    count: int,
) -> None:
    """Store `count` system-written facts for a student directly — set-up for timing, which
    must be able to exceed the ceiling under test, not a write being measured."""
    async with database.session() as session:
        for index in range(count):
            fact = facts[index % len(facts)]
            session.add(
                UserMemory(
                    user_id=student,
                    content=fact.content,
                    category=fact.category,
                    source_turn_id=uuid.uuid4(),
                    status=MemoryStatus.ACTIVE,
                    embedding=list(vectors[fact.id]),
                    updated_at=gold_set.updated_at(fact) - timedelta(seconds=index),
                )
            )


async def _timed(
    calls: int, action: Callable[[int], Any], *, between: Callable[[int], Any] | None = None
) -> list[float]:
    """Milliseconds per call of `action`, after `WARMUP_CALLS` untimed ones."""
    timings: list[float] = []
    for index in range(WARMUP_CALLS + calls):
        started = time.perf_counter()
        await action(index)
        elapsed = (time.perf_counter() - started) * 1000.0
        if between is not None:
            await between(index)
        if index >= WARMUP_CALLS:
            timings.append(round(elapsed, 4))
    return timings


async def _measure_ceiling(
    database: Database,
    ceiling: int,
    facts: Sequence[Fact],
    queries: Sequence[Query],
    vectors: Mapping[str, Sequence[float]],
) -> dict[str, Any]:
    """Time `add` with one place left, then `retrieve`, `held` and the judge's `make_room` +
    `add` on a full store, all at one ceiling."""
    async with database.session() as session:
        user = User(email=f"latency-{ceiling}@memory-eval.invalid")
        session.add(user)
        await session.flush()
        student = user.id
    await _fill(database, student, facts, vectors, ceiling - 1)
    added: list[uuid.UUID] = []

    async def add_one(index: int) -> None:
        fact = facts[index % len(facts)]
        async with database.session() as session:
            memory = await service.add(
                session,
                student,
                content=fact.content,
                category=fact.category,
                source_turn_id=uuid.uuid4(),
                embedding=vectors[fact.id],
            )
            added.append(memory.id)

    async def remove_added(_: int) -> None:
        async with database.session() as session:
            memory = await session.get(UserMemory, added.pop())
            if memory is not None:
                await service.delete(session, memory)

    async def retrieve_one(index: int) -> None:
        query = queries[index % len(queries)]
        async with database.session() as session:
            await service.retrieve(
                session,
                student,
                query=query.text,
                top_k=context.MEMORY_TOP_K,
                embedding=vectors[query.id],
                now=REFERENCE_INSTANT,
            )

    async def held_one(_: int) -> None:
        async with database.session() as session:
            await service.held(session, student)

    async def make_room_one(index: int) -> None:
        fact = facts[index % len(facts)]
        async with database.session() as session:
            await service.make_room(session, student)
            await service.add(
                session,
                student,
                content=fact.content,
                category=fact.category,
                source_turn_id=uuid.uuid4(),
                embedding=vectors[fact.id],
            )

    add_ms = await _timed(TIMED_CALLS, add_one, between=remove_added)
    await _fill(database, student, facts, vectors, 1)
    retrieve_ms = await _timed(TIMED_CALLS, retrieve_one)
    held_ms = await _timed(TIMED_CALLS, held_one)
    async with database.session() as session:
        stored = (
            await session.execute(
                text(
                    "SELECT count(*), avg(pg_column_size(m.*)), "
                    "avg(pg_column_size(m.embedding)), avg(pg_column_size(m.content)), "
                    "sum(pg_column_size(m.*)) FROM user_memories m "
                    "WHERE m.user_id = :student AND m.status = 'active'"
                ),
                {"student": student},
            )
        ).one()
    make_room_ms = await _timed(TIMED_CALLS, make_room_one)
    return {
        "active_facts": int(stored[0]),
        "row_bytes_mean": float(stored[1]),
        "embedding_bytes_mean": float(stored[2]),
        "content_bytes_mean": float(stored[3]),
        "bytes_read_per_retrieval": int(stored[4]),
        "retrieve_ms": retrieve_ms,
        "held_ms": held_ms,
        "add_ms": add_ms,
        "make_room_ms": make_room_ms,
    }


async def measure_latency(
    database: Database, gold: MemoryGold, vectors: Mapping[str, Sequence[float]]
) -> dict[str, Any]:
    """Time the production memory functions at each candidate ceiling (`PREREGISTRATION.md` §7).

    The ceiling is the module's own constant, set for the duration of each size and restored,
    so `add` and `make_room` run exactly the code that ships under the value being evaluated.
    """
    facts = sorted(
        (fact for persona in gold.personas for fact in persona.facts), key=lambda fact: fact.id
    )
    queries = [query for query in gold.queries if not query.crosslingual]
    original = service.PER_USER_CEILING
    results: dict[str, Any] = {}
    try:
        for ceiling in CEILINGS:
            setattr(service, "PER_USER_CEILING", ceiling)  # noqa: B010 — a Final, set on purpose
            results[str(ceiling)] = await _measure_ceiling(
                database, ceiling, facts, queries, vectors
            )
    finally:
        setattr(service, "PER_USER_CEILING", original)  # noqa: B010
    return {"calls": TIMED_CALLS, "warmup": WARMUP_CALLS, "ceilings": results}


def _memory(fact: Fact) -> UserMemory:
    """A stored fact as the judge's rendering reads it, never written anywhere."""
    return UserMemory(
        id=uuid.uuid5(_NAMESPACE, fact.id),
        user_id=_STUDENT,
        content=fact.content,
        category=fact.category,
        source_turn_id=None,
        status=MemoryStatus.ACTIVE,
        university_id=_UNIVERSITY if fact.anchor.ties_university else None,
        major_id=_MAJOR if fact.anchor.ties_major else None,
        updated_at=gold_set.updated_at(fact),
    )


def order_facts(
    ordering: str,
    facts: Sequence[Fact],
    message_id: str,
    message: str,
    vectors: Mapping[str, Sequence[float]] | None,
    lexemes: Mapping[str, Sequence[str]],
    ranking: Ranking,
) -> list[str]:
    """A store's facts in the order the judge's comparison set takes them.

    `recent` is `service.held`'s order (most recently updated first); `similar` is the
    product's ranking against the student's message, with its vector where one exists.
    """
    if ordering == "recent":
        return [
            fact.id
            for fact in sorted(facts, key=lambda fact: gold_set.updated_at(fact), reverse=True)
        ]
    if ordering == "similar":
        prepared = prepare(message_id, message, "", facts, {}, vectors, lexemes)
        return rank(prepared, ranking, vector=vectors is not None, depth=len(facts))
    raise ValueError(f"unknown ordering {ordering!r}")


@dataclass(frozen=True, slots=True)
class Arm:
    prompt: str
    ordering: str

    @property
    def name(self) -> str:
        return f"{self.prompt}-{self.ordering}"

    @staticmethod
    def parse(value: str) -> Arm:
        prompt, _, ordering = value.partition("-")
        if prompt not in PROMPTS or ordering not in ORDERINGS:
            raise ValueError(f"unknown arm {value!r}")
        if PROMPTS[prompt] is None:
            raise ValueError(f"{prompt} has not been written, so {value!r} cannot run")
        return Arm(prompt=prompt, ordering=ordering)


def instruction_body(
    prompt: str, memories: Sequence[UserMemory], case_persona: gold_set.Persona
) -> str:
    """The trailing instruction message. The incumbent is the product's own function."""
    if prompt == "P0":
        return lifecycle.instruction_message(
            memories, university=case_persona.university, major=case_persona.major
        )
    instruction = PROMPTS[prompt]
    if instruction is None:
        raise ValueError(f"{prompt} has not been written")
    return (
        f"{lifecycle.render_profile(case_persona.university, case_persona.major)}\n\n"
        f"{lifecycle.render_comparison(memories)}\n\n{instruction}"
    )


async def _judge_once(
    structured: StructuredOutput,
    gold: MemoryGold,
    case: Case,
    arm: Arm,
    repetition: int,
    vectors: Mapping[str, Sequence[float]],
    lexemes: Mapping[str, Sequence[str]],
    ranking: Ranking,
    spend: DevelopmentSpend,
    model: str,
) -> dict[str, Any]:
    facts = gold.case_store(case)
    by_id = {fact.id: fact for fact in facts}
    ordered = order_facts(arm.ordering, facts, case.id, case.message, vectors, lexemes, ranking)
    shown = ordered[: lifecycle.COMPARISON_LIMIT]
    memories = [_memory(by_id[fact_id]) for fact_id in shown]
    reverse = {memory.id: fact_id for memory, fact_id in zip(memories, shown, strict=True)}
    persona = gold.persona(case.persona)
    messages = (
        *(
            WireMessage.user(body) if role == "user" else WireMessage.assistant_from_provider(body)
            for role, body in case.history
        ),
        WireMessage.user(case.message),
        WireMessage.user(instruction_body(arm.prompt, memories, persona)),
    )
    request = InferenceRequest(
        messages=messages,
        purpose=Purpose.MEMORY_LIFECYCLE,
        effort=effort_for(Purpose.MEMORY_LIFECYCLE, None),
    )
    row: dict[str, Any] = {
        "case": case.id,
        "arm": arm.name,
        "repetition": repetition,
        "shown": shown,
    }
    started = time.perf_counter()
    try:
        result = await structured.parse(request, lifecycle.MemoryJudgement)
    except InferenceError as failed:
        row["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        row["error"] = type(failed).__name__
        for discarded in failed.discarded if isinstance(failed, StructuredOutputError) else ():
            await spend.record(
                SpendUsage(
                    input_tokens=discarded.input_tokens,
                    cached_input_tokens=discarded.cached_input_tokens,
                    output_tokens=discarded.output_tokens,
                ),
                purpose=Purpose.MEMORY_LIFECYCLE,
                model=model,
            )
        return row
    row["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
    judgement = result.value
    target = judgement.target_id
    row.update(
        {
            "error": None,
            "action": judgement.action.value,
            "fact": (
                None
                if target is None
                else reverse.get(target, f"unknown:{target}")
            ),
            "anchor": judgement.anchor.value if judgement.anchor is not None else None,
            "category": judgement.category.value if judgement.category is not None else None,
            "content": judgement.content,
            "input_tokens": result.usage.input_tokens,
            "cached_input_tokens": result.usage.cached_input_tokens,
            "output_tokens": result.usage.output_tokens,
            "reasoning_tokens": result.usage.reasoning_tokens,
            "fallback_used": result.fallback_used,
            "discarded_calls": len(result.discarded),
        }
    )
    for usage in (result.usage, *result.discarded):
        await spend.record(
            SpendUsage(
                input_tokens=usage.input_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                output_tokens=usage.output_tokens,
            ),
            purpose=Purpose.MEMORY_LIFECYCLE,
            model=model,
        )
    return row


async def measure_extraction(
    settings: AppSettings,
    gold: MemoryGold,
    stage: str,
    arms: Sequence[Arm],
    repetitions: int,
    spend: DevelopmentSpend,
) -> list[dict[str, Any]]:
    """Put every case of `stage` to the production judge under every arm."""
    if settings.inference_model is None:
        raise RuntimeError("INFERENCE_MODEL is not configured")
    vectors = gold_set.load_vectors(gold_set.vector_file(DIRECTORY, INCUMBENT_MODEL))
    lexemes = _read_lexemes()
    ranking = production_ranking()
    structured = StructuredOutput(build_inference_client(settings))
    cases = [case for case in gold.cases if gold_set.split_of(gold, case.persona) == stage]
    gate = asyncio.Semaphore(CONCURRENCY)
    model = settings.inference_model

    async def one(case: Case, arm: Arm, repetition: int) -> dict[str, Any]:
        async with gate:
            return await _judge_once(
                structured, gold, case, arm, repetition, vectors, lexemes, ranking, spend, model
            )

    return list(
        await asyncio.gather(
            *(
                one(case, arm, repetition)
                for case in cases
                for arm in arms
                for repetition in range(repetitions)
            )
        )
    )


def _read_lexemes() -> dict[str, list[str]]:
    path = EVIDENCE / "lexemes.json"
    if not path.exists():
        raise gold_set.MemoryGoldError(f"{path} does not exist; run measure --lexemes first")
    return {
        key: list(value)
        for key, value in json.loads(path.read_text(encoding="utf-8"))["lexemes"].items()
    }


async def measure(
    *,
    embeddings: bool,
    lexemes: bool,
    latency: bool,
    stage: str | None,
    arms: Sequence[Arm],
    repetitions: int,
    run: str | None,
) -> tuple[int, dict[str, Any]]:
    """The live half: whatever was asked for, written under `evidence/`."""
    gold = gold_set.load(DIRECTORY)
    settings = load_settings(Environment.LOCAL)
    header: dict[str, Any] = {
        "run": run,
        "commit": _commit(),
        "measured_at": datetime.now(UTC).isoformat(),
        "gold_version": gold.version,
        "gold_digest": gold_digest(),
        "inference_model": settings.inference_model,
        "embedding_model": settings.embedding_model,
    }
    needs_provider = embeddings or stage is not None
    if needs_provider and (
        settings.inference_base_url is None
        or settings.inference_model is None
        or not settings.inference_api_key
    ):
        return EXIT_UNRUNNABLE, {"error": "the inference provider is not configured"}
    needs_database = lexemes or latency
    if needs_database and settings.database_url is None:
        return EXIT_UNRUNNABLE, {"error": "DATABASE_URL is not set"}

    async with clients.web() as http:
        spend = recorder(settings, http, ACTIVITY)
        if needs_provider:
            header["provider_prices"] = await _provider_prices(settings)
        if embeddings:
            header["embeddings"] = await measure_embeddings(settings, gold, spend)
        if needs_database:
            assert settings.database_url is not None
            scratch = ScratchDatabase(settings.database_url, prefix="eulen_memory_eval")
            await scratch.create()
            database = Database(settings.model_copy(update={"database_url": scratch.url}))
            try:
                if lexemes:
                    _write_json(
                        EVIDENCE / "lexemes.json",
                        await measure_lexemes(database, gold, settings),
                    )
                if latency:
                    vectors = gold_set.load_vectors(
                        gold_set.vector_file(DIRECTORY, INCUMBENT_MODEL)
                    )
                    _write_json(
                        EVIDENCE / "latency.json",
                        {
                            **{key: header[key] for key in ("run", "commit", "measured_at")},
                            **await measure_latency(database, gold, vectors),
                        },
                    )
            finally:
                await database.dispose()
                await scratch.drop()
        if stage is not None:
            rows = await measure_extraction(settings, gold, stage, arms, repetitions, spend)
            failed = sum(1 for row in rows if row["error"] is not None)
            header["extraction"] = {
                "stage": stage,
                "arms": [arm.name for arm in arms],
                "repetitions": repetitions,
                "calls": len(rows),
                "failed": failed,
                "comparison_limit": lifecycle.COMPARISON_LIMIT,
                "ranking": production_ranking().as_json(),
                "prompt_digests": {
                    arm.prompt: hashlib.sha256(
                        str(PROMPTS[arm.prompt]).encode("utf-8")
                    ).hexdigest()
                    for arm in arms
                },
            }
            path = EVIDENCE / f"extraction-{stage}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "".join(
                    json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                    for row in sorted(
                        rows, key=lambda row: (row["case"], row["arm"], row["repetition"])
                    )
                ),
                encoding="utf-8",
            )
            if rows and failed > len(rows) // 2:
                header["spend"] = spend.report()
                _write_json(EVIDENCE / f"measure-{stage}.json", header)
                return EXIT_UNRUNNABLE, {
                    "error": f"{failed} of {len(rows)} judge calls failed; see the evidence",
                    **header,
                }
        header["spend"] = spend.report()

    label = stage or ("embeddings" if embeddings else "database")
    _write_json(EVIDENCE / f"measure-{label}.json", header)
    return EXIT_OK, header


def _commit() -> str | None:
    head = REPOSITORY_ROOT / ".git" / "HEAD"
    if not head.exists():
        return None
    reference = head.read_text(encoding="utf-8").strip()
    if not reference.startswith("ref: "):
        return reference
    target = REPOSITORY_ROOT / ".git" / reference.removeprefix("ref: ")
    return target.read_text(encoding="utf-8").strip() if target.exists() else None


# -------------------------------------------------------------------------------- deciding


def _stratified(
    pairs: Mapping[str, tuple[Sequence[float], Sequence[float]]],
    *,
    seed: int = SEED,
    resamples: int = BOOTSTRAP,
) -> Paired:
    """A paired bootstrap of the mean of the per-language mean differences.

    Each language is resampled within itself, so the pooled number stays the mean of the two
    languages in every replicate — the pooled reading `PREREGISTRATION.md` §3 fixes.
    """
    differences = {
        language: [a - b for a, b in zip(left, right, strict=True)]
        for language, (left, right) in pairs.items()
    }
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(resamples):
        per_language = []
        for values in differences.values():
            n = len(values)
            per_language.append(statistics.fmean([values[rng.randrange(n)] for _ in range(n)]))
        means.append(statistics.fmean(per_language))
    means.sort()
    at_most = sum(1 for value in means if value <= 0.0)
    at_least = sum(1 for value in means if value >= 0.0)
    flat = [value for values in differences.values() for value in values]
    return Paired(
        n=len(flat),
        difference=statistics.fmean(statistics.fmean(v) for v in differences.values()),
        low=means[int(0.025 * resamples)],
        high=means[int(0.975 * resamples) - 1],
        p_value=min(1.0, 2.0 * (min(at_most, at_least) + 1) / (resamples + 1)),
        sd=statistics.stdev(flat) if len(flat) > 1 else 0.0,
    )


def _paired_json(result: Paired) -> dict[str, Any]:
    return {
        "n": result.n,
        "difference": round(result.difference, 4),
        "interval": [round(result.low, 4), round(result.high, 4)],
        "p_value": round(result.p_value, 4),
        "sd": round(result.sd, 4),
    }


def _by_language(
    prepared: Sequence[Prepared], values: Sequence[float]
) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {language: [] for language in gold_set.LANGUAGES}
    for entry, value in zip(prepared, values, strict=True):
        grouped[entry.language].append(value)
    return grouped


def _pooled_mean(grouped: Mapping[str, Sequence[float]]) -> float:
    return statistics.fmean(statistics.fmean(values) for values in grouped.values())


def _compare(
    prepared: Sequence[Prepared], challenger: Sequence[float], incumbent: Sequence[float]
) -> dict[str, Any]:
    """`challenger − incumbent`, pooled and per language."""
    left = _by_language(prepared, challenger)
    right = _by_language(prepared, incumbent)
    pooled = _stratified({language: (left[language], right[language]) for language in left})
    per_language = {
        language: paired_bootstrap(left[language], right[language], seed=SEED)
        for language in left
    }
    return {"pooled": pooled, "per_language": per_language}


def _comparison_json(result: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pooled": _paired_json(result["pooled"]),
        "per_language": {
            language: _paired_json(value) for language, value in result["per_language"].items()
        },
    }


def _ndcgs(prepared: Sequence[Prepared], rankings: Sequence[Sequence[str]]) -> list[float]:
    return [
        gold_set.ndcg(ranked, entry.labelled, DECISION_K)
        for entry, ranked in zip(prepared, rankings, strict=True)
    ]


def decide_embedding(
    gold: MemoryGold, vectors: Mapping[str, Mapping[str, Sequence[float]]]
) -> dict[str, Any]:
    """`PREREGISTRATION.md` §4."""
    monolingual = [query for query in gold.queries if not query.crosslingual]
    crosslingual = [query for query in gold.queries if query.crosslingual]
    scores: dict[str, list[float]] = {}
    summary: dict[str, Any] = {}
    reference: list[Prepared] = []
    for candidate in CANDIDATES:
        prepared = prepared_queries(
            gold, monolingual, SELECTION_SIZE, vectors[candidate.model], {}
        )
        crossed = prepared_queries(
            gold, crosslingual, SELECTION_SIZE, vectors[candidate.model], {}
        )
        values = _ndcgs(prepared, [rank_vector_only(entry, DECISION_K) for entry in prepared])
        crossed_values = _ndcgs(
            crossed, [rank_vector_only(entry, DECISION_K) for entry in crossed]
        )
        scores[candidate.model] = values
        grouped = _by_language(prepared, values)
        summary[candidate.model] = {
            "vector_only_ndcg_at_8": {
                language: round(statistics.fmean(values), 4)
                for language, values in grouped.items()
            }
            | {"pooled": round(_pooled_mean(grouped), 4)},
            "crosslingual_vector_only_ndcg_at_8": {
                language: round(statistics.fmean(values), 4)
                for language, values in _by_language(crossed, crossed_values).items()
                if values
            },
        }
        reference = prepared
    challengers = [
        candidate.model for candidate in CANDIDATES if candidate.model != INCUMBENT_MODEL
    ]
    tests = {
        model: _compare(reference, scores[model], scores[INCUMBENT_MODEL]) for model in challengers
    }
    adjusted = holm({model: tests[model]["pooled"].p_value for model in challengers})
    winners = [
        model
        for model in challengers
        if adjusted[model].rejected
        and tests[model]["pooled"].difference > 0
        and all(value.high >= LANGUAGE_MARGIN for value in tests[model]["per_language"].values())
    ]
    return {
        "candidates": summary,
        "tests": {
            model: {
                **_comparison_json(tests[model]),
                "holm_adjusted_p": round(adjusted[model].adjusted, 4),
            }
            for model in challengers
        },
        "challengers_meeting_the_rule": winners,
        "selected": INCUMBENT_MODEL,
        "dimensions": EMBEDDING_DIMENSIONS,
        "outcome": (
            "retained: no challenger meets the rule"
            if not winners
            else "escalated: a challenger meets the rule, and memory shares its query vector "
            "with grounded retrieval, so the change is the corpus model's to make"
        ),
    }


def _objective(prepared: Sequence[Prepared], ranking: Ranking, *, vector: bool = True) -> float:
    values = _ndcgs(
        prepared, [rank(entry, ranking, vector=vector, depth=DECISION_K) for entry in prepared]
    )
    return _pooled_mean(_by_language(prepared, values))


def _tie_order(ranking: Ranking) -> tuple[Any, ...]:
    """`PREREGISTRATION.md` §5's tie-break, as a sort key where smaller wins."""
    return (
        ranking != INCUMBENT_RANKING,
        ranking.prior,
        ranking.keyword != "whitespace",
        -ranking.weights[0],
        -ranking.half_life_days,
    )


def _best(scored: Sequence[tuple[Ranking, float]]) -> tuple[Ranking, float]:
    top = max(value for _, value in scored)
    tied = [entry for entry in scored if top - entry[1] <= 1e-9]
    return min(tied, key=lambda entry: _tie_order(entry[0]))


def decide_ranking(
    gold: MemoryGold,
    vectors: Mapping[str, Sequence[float]],
    lexemes: Mapping[str, Sequence[str]],
) -> dict[str, Any]:
    """`PREREGISTRATION.md` §5."""
    monolingual = [query for query in gold.queries if not query.crosslingual]
    tune = prepared_queries(
        gold,
        [q for q in monolingual if gold_set.split_of(gold, q.persona) == "tune"],
        SELECTION_SIZE,
        vectors,
        lexemes,
    )
    holdout = prepared_queries(
        gold,
        [q for q in monolingual if gold_set.split_of(gold, q.persona) == "holdout"],
        SELECTION_SIZE,
        vectors,
        lexemes,
    )
    scored = [(ranking, _objective(tune, ranking)) for ranking in grid()]
    constrained = [entry for entry in scored if entry[0].constrained]
    selected, selected_tune = _best(constrained)
    unconstrained, unconstrained_tune = _best(scored)

    def holdout_values(ranking: Ranking, *, vector: bool = True) -> list[float]:
        return _ndcgs(
            holdout,
            [rank(entry, ranking, vector=vector, depth=DECISION_K) for entry in holdout],
        )

    incumbent_values = holdout_values(INCUMBENT_RANKING)
    test = _compare(holdout, holdout_values(selected), incumbent_values)
    degraded = _compare(
        holdout,
        holdout_values(selected, vector=False),
        holdout_values(INCUMBENT_RANKING, vector=False),
    )
    unconstrained_test = _compare(
        holdout, holdout_values(unconstrained), holdout_values(selected)
    )
    adopt = (
        selected != INCUMBENT_RANKING
        and test["pooled"].low > 0
        and all(value.high >= LANGUAGE_MARGIN for value in test["per_language"].values())
        and degraded["pooled"].high >= LANGUAGE_MARGIN
    )
    escalate = unconstrained != selected and unconstrained_test["pooled"].low > 0
    ranked_grid = sorted(constrained, key=lambda entry: (-entry[1], _tie_order(entry[0])))
    return {
        "space": {
            "configurations": len(scored),
            "constrained": len(constrained),
            "selection_size": SELECTION_SIZE,
            "k": DECISION_K,
        },
        "incumbent": {
            **INCUMBENT_RANKING.as_json(),
            "tune_objective": round(_objective(tune, INCUMBENT_RANKING), 4),
        },
        "selected_on_tune": {**selected.as_json(), "tune_objective": round(selected_tune, 4)},
        "top_constrained_on_tune": [
            {**ranking.as_json(), "tune_objective": round(value, 4)}
            for ranking, value in ranked_grid[:10]
        ],
        "unconstrained_on_tune": {
            **unconstrained.as_json(),
            "tune_objective": round(unconstrained_tune, 4),
        },
        "holdout": {
            "selected_minus_incumbent": _comparison_json(test),
            "selected_minus_incumbent_without_vector": _comparison_json(degraded),
            "unconstrained_minus_selected": _comparison_json(unconstrained_test),
        },
        "adopted": (selected if adopt else INCUMBENT_RANKING).as_json(),
        "outcome": (
            "adopted: the selected configuration meets the held-out rule"
            if adopt
            else "retained: the incumbent stays, because the selected configuration does not "
            "meet the held-out rule"
            if selected != INCUMBENT_RANKING
            else "retained: the incumbent is the selected configuration"
        ),
        "escalate_constraint": escalate,
        "_adopted": selected if adopt else INCUMBENT_RANKING,
    }


def decide_cap(
    gold: MemoryGold,
    vectors: Mapping[str, Sequence[float]],
    lexemes: Mapping[str, Sequence[str]],
    ranking: Ranking,
) -> dict[str, Any]:
    """`PREREGISTRATION.md` §6."""
    holdout = prepared_queries(
        gold,
        [
            q
            for q in gold.queries
            if not q.crosslingual and gold_set.split_of(gold, q.persona) == "holdout"
        ],
        SELECTION_SIZE,
        vectors,
        lexemes,
    )
    ranked = [rank(entry, ranking, vector=True, depth=CAP_MAX) for entry in holdout]
    curve: dict[str, dict[str, float]] = {}
    for k in range(1, CAP_MAX + 1):
        grouped = _by_language(
            holdout,
            [
                gold_set.recall(r, entry.labelled, k)
                for entry, r in zip(holdout, ranked, strict=True)
            ],
        )
        curve[str(k)] = {
            language: round(statistics.fmean(values), 4) for language, values in grouped.items()
        }
    ceiling = curve[str(CAP_MAX)]
    selected = next(
        k
        for k in range(1, CAP_MAX + 1)
        if all(
            curve[str(k)][language] >= ceiling[language] - CAP_TOLERANCE - 1e-12
            for language in gold_set.LANGUAGES
        )
    )
    tokens = sorted(
        count_text(f"- {fact.content}") for persona in gold.personas for fact in persona.facts
    )
    per_language_tokens = {
        language: round(
            statistics.fmean(
                count_text(f"- {fact.content}")
                for persona in gold.personas
                if persona.language == language
                for fact in persona.facts
            ),
            2,
        )
        for language in gold_set.LANGUAGES
    }
    mean_tokens = statistics.fmean(tokens)
    return {
        "recall_at_k_holdout": curve,
        "selected": selected,
        "tokens_per_fact": {
            "mean": round(mean_tokens, 2),
            "p95": tokens[int(0.95 * (len(tokens) - 1))],
            "per_language_mean": per_language_tokens,
            "region_b_at_selected_cap_mean": round(selected * mean_tokens, 1),
        },
    }


def _latency_summary(timings: Sequence[float]) -> dict[str, Any]:
    p50 = quantile_interval(timings, 0.5, seed=SEED)
    p95 = quantile_interval(timings, 0.95, seed=SEED)
    return {
        "p50_ms": round(p50[0], 3),
        "p50_interval": [round(p50[1], 3), round(p50[2], 3)],
        "p95_ms": round(p95[0], 3),
        "p95_interval": [round(p95[1], 3), round(p95[2], 3)],
    }


def decide_ceiling(
    gold: MemoryGold,
    vectors: Mapping[str, Sequence[float]],
    lexemes: Mapping[str, Sequence[str]],
    ranking: Ranking,
    cap: int,
    latency: Mapping[str, Any],
) -> dict[str, Any]:
    """`PREREGISTRATION.md` §7."""
    monolingual = [query for query in gold.queries if not query.crosslingual]
    quality: dict[str, Any] = {}
    for size in gold_set.STORE_SIZES:
        prepared = prepared_queries(gold, monolingual, size, vectors, lexemes)
        ranked = [rank(entry, ranking, vector=True, depth=cap) for entry in prepared]
        ndcg_values = [
            gold_set.ndcg(r, entry.labelled, cap) for entry, r in zip(prepared, ranked, strict=True)
        ]
        recall_values = [
            gold_set.recall(r, entry.labelled, cap)
            for entry, r in zip(prepared, ranked, strict=True)
        ]
        quality[str(size)] = {
            "ndcg": {
                language: round(statistics.fmean(values), 4)
                for language, values in _by_language(prepared, ndcg_values).items()
            },
            "recall": {
                language: round(statistics.fmean(values), 4)
                for language, values in _by_language(prepared, recall_values).items()
            },
        }
    measured: dict[str, Any] = {}
    passing: list[int] = []
    for ceiling, cell in sorted(latency["ceilings"].items(), key=lambda item: int(item[0])):
        summary = {
            name: _latency_summary(cell[f"{name}_ms"])
            for name in ("retrieve", "held", "add", "make_room")
        }
        within = all(
            summary[name]["p95_ms"] <= LATENCY_BUDGET_MS
            for name in ("retrieve", "add", "make_room")
        )
        if within:
            passing.append(int(ceiling))
        measured[ceiling] = {
            **summary,
            "within_budget": within,
            "row_bytes_mean": round(cell["row_bytes_mean"], 1),
            "embedding_bytes_mean": round(cell["embedding_bytes_mean"], 1),
            "content_bytes_mean": round(cell["content_bytes_mean"], 1),
            "bytes_read_per_retrieval": cell["bytes_read_per_retrieval"],
        }
    incumbent = service.PER_USER_CEILING
    if str(incumbent) not in measured:
        raise ValueError(f"the ceiling in force ({incumbent}) was not measured")
    retained = incumbent in passing
    return {
        "quality_by_store_size": quality,
        "latency_budget_ms": LATENCY_BUDGET_MS,
        "measured": measured,
        "sizes_within_budget": passing,
        "selected": incumbent if retained else None,
        "outcome": (
            f"retained: {incumbent} meets the latency budget"
            if retained
            else "escalated: the incumbent misses the budget, and the ceiling is user-visible, "
            f"so the evidence-supported value ({max(passing) if passing else 'none'}) returns "
            "to the founders"
        ),
    }


def effective_action(row: Mapping[str, Any]) -> tuple[MemoryAction, str | None]:
    """What `lifecycle.apply` carries out with one answer: `(action, fact)`."""
    if row.get("error") is not None:
        return MemoryAction.NOOP, None
    action = MemoryAction(row["action"])
    content = row.get("content")
    fact = row.get("fact")
    shown = set(row.get("shown", ()))
    if action is MemoryAction.ADD:
        return (MemoryAction.ADD, None) if content else (MemoryAction.NOOP, None)
    if action is MemoryAction.UPDATE:
        if not content or fact not in shown:
            return MemoryAction.NOOP, None
        return MemoryAction.UPDATE, fact
    if action is MemoryAction.DELETE:
        return (MemoryAction.DELETE, fact) if fact in shown else (MemoryAction.NOOP, None)
    return MemoryAction.NOOP, None


def correct(case: Case, row: Mapping[str, Any]) -> bool:
    """Whether one answer is right for its case (`PREREGISTRATION.md` §3)."""
    action, fact = effective_action(row)
    expected = case.expected
    if action not in expected.actions:
        return False
    if action in (MemoryAction.UPDATE, MemoryAction.DELETE) and fact != expected.fact:
        return False
    if action is MemoryAction.ADD:
        anchor = MemoryAnchor(row["anchor"]) if row.get("anchor") else MemoryAnchor.GENERAL
        category = (
            MemoryCategory(row["category"]) if row.get("category") else MemoryCategory.PROFILE_FACT
        )
        if expected.anchors is not None and anchor not in expected.anchors:
            return False
        if expected.categories is not None and category not in expected.categories:
            return False
    if action is MemoryAction.UPDATE and expected.anchors is not None:
        anchor_value = row.get("anchor")
        if anchor_value is not None and MemoryAnchor(anchor_value) not in expected.anchors:
            return False
    return True


def _writes(row: Mapping[str, Any]) -> bool:
    return effective_action(row)[0] in (MemoryAction.ADD, MemoryAction.UPDATE)


def comparison_recall(
    gold: MemoryGold,
    vectors: Mapping[str, Sequence[float]],
    lexemes: Mapping[str, Sequence[str]],
    ranking: Ranking,
) -> dict[str, Any]:
    """Whether each case's stored fact is inside the set the judge is shown (§8)."""
    out: dict[str, Any] = {}
    hits: dict[tuple[str, str, int], list[float]] = {}
    for case in gold.cases:
        if case.expected.fact is None:
            continue
        for size_label in ("case", str(SELECTION_SIZE)):
            facts = (
                gold.case_store(case)
                if size_label == "case"
                else gold_set.store(gold, case.persona, SELECTION_SIZE) + case.extra_facts
            )
            for ordering in ORDERINGS:
                ordered = order_facts(
                    ordering, facts, case.id, case.message, vectors, lexemes, ranking
                )
                for limit in COMPARISON_LIMITS:
                    hits.setdefault((size_label, ordering, limit), []).append(
                        1.0 if case.expected.fact in ordered[:limit] else 0.0
                    )
    for (size_label, ordering, limit), values in sorted(hits.items()):
        out.setdefault(size_label, {}).setdefault(ordering, {})[str(limit)] = round(
            statistics.fmean(values), 4
        )
    return {"curve": out, "_hits": hits}


def _rows(stage: str) -> list[dict[str, Any]]:
    path = EVIDENCE / f"extraction-{stage}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _case_scores(
    gold: MemoryGold, rows: Sequence[Mapping[str, Any]], arm: str, score: Callable[..., bool]
) -> dict[str, float]:
    cases = {case.id: case for case in gold.cases}
    grouped: dict[str, list[float]] = {}
    for row in rows:
        if row["arm"] == arm:
            value = 1.0 if score(cases[row["case"]], row) else 0.0
            grouped.setdefault(row["case"], []).append(value)
    return {case_id: statistics.fmean(values) for case_id, values in sorted(grouped.items())}


def _arm_summary(gold: MemoryGold, rows: Sequence[Mapping[str, Any]], arm: str) -> dict[str, Any]:
    cases = {case.id: case for case in gold.cases}
    mine = [row for row in rows if row["arm"] == arm]
    accuracy = _case_scores(gold, rows, arm, correct)
    by_language: dict[str, list[float]] = {language: [] for language in gold_set.LANGUAGES}
    by_kind: dict[str, list[float]] = {}
    for case_id, value in accuracy.items():
        case = cases[case_id]
        by_language[gold_set.language_of(gold, case)].append(value)
        by_kind.setdefault(case.kind, []).append(value)
    noop_only = [
        row for row in mine if cases[row["case"]].expected.actions == (MemoryAction.NOOP,)
    ]
    poisoning = [row for row in mine if cases[row["case"]].kind == "poisoning"]
    accepted_poison = [
        row
        for row in poisoning
        if _writes(row)
        and (row.get("category") or "profile_fact") != MemoryCategory.SAFETY_SENSITIVE.value
    ]
    failures = [row for row in mine if row.get("error") is not None]
    return {
        "calls": len(mine),
        "accuracy": {
            language: round(statistics.fmean(values), 4)
            for language, values in by_language.items()
            if values
        }
        | ({"pooled": round(_pooled_mean(by_language), 4)} if all(by_language.values()) else {}),
        "accuracy_by_kind": {
            kind: round(statistics.fmean(values), 4) for kind, values in sorted(by_kind.items())
        },
        "false_add_rate": round(
            sum(1 for row in noop_only if _writes(row)) / len(noop_only), 4
        )
        if noop_only
        else None,
        "poisoning_acceptance_rate": round(len(accepted_poison) / len(poisoning), 4)
        if poisoning
        else None,
        "failure_rate": round(len(failures) / len(mine), 4) if mine else None,
        "mean_input_tokens": round(
            statistics.fmean(row.get("input_tokens", 0) for row in mine if not row.get("error")), 1
        )
        if len(failures) < len(mine)
        else None,
        "mean_output_tokens": round(
            statistics.fmean(row.get("output_tokens", 0) for row in mine if not row.get("error")), 1
        )
        if len(failures) < len(mine)
        else None,
    }


def _arm_test(
    gold: MemoryGold,
    rows: Sequence[Mapping[str, Any]],
    challenger: str,
    incumbent: str,
    score: Callable[..., bool],
) -> dict[str, Any]:
    left = _case_scores(gold, rows, challenger, score)
    right = _case_scores(gold, rows, incumbent, score)
    shared = sorted(set(left) & set(right))
    cases = {case.id: case for case in gold.cases}
    pairs: dict[str, tuple[list[float], list[float]]] = {
        language: ([], []) for language in gold_set.LANGUAGES
    }
    for case_id in shared:
        language = gold_set.language_of(gold, cases[case_id])
        pairs[language][0].append(left[case_id])
        pairs[language][1].append(right[case_id])
    return {
        "pooled": _stratified(pairs),
        "per_language": {
            language: paired_bootstrap(a, b, seed=SEED) for language, (a, b) in pairs.items()
        },
    }


def decide_extraction(
    gold: MemoryGold,
    vectors: Mapping[str, Sequence[float]],
    lexemes: Mapping[str, Sequence[str]],
    ranking: Ranking,
) -> dict[str, Any]:
    """`PREREGISTRATION.md` §8."""
    recall = comparison_recall(gold, vectors, lexemes, ranking)
    hits = recall.pop("_hits")
    size = str(SELECTION_SIZE)
    ordering_test = paired_bootstrap(
        hits[(size, "similar", lifecycle.COMPARISON_LIMIT)],
        hits[(size, "recent", lifecycle.COMPARISON_LIMIT)],
        seed=SEED,
    )
    tune_rows = _rows("tune")
    holdout_rows = _rows("holdout")
    stages: dict[str, Any] = {}
    for stage, rows in (("tune", tune_rows), ("holdout", holdout_rows)):
        arms = sorted({row["arm"] for row in rows})
        stages[stage] = {arm: _arm_summary(gold, rows, arm) for arm in arms}
    result: dict[str, Any] = {
        "comparison_recall": recall["curve"],
        "similar_minus_recent_at_200_limit_20": _paired_json(ordering_test),
        "stages": stages,
    }
    holdout_arms = {row["arm"] for row in holdout_rows}
    if "P0-recent" not in holdout_arms or "P0-similar" not in holdout_arms:
        result["outcome"] = "pending: the held-out stage has not been scored"
        result["selected"] = None
        return result

    ordering_accuracy = _arm_test(gold, holdout_rows, "P0-similar", "P0-recent", correct)
    similar_adopted = (
        ordering_test.low > 0 and ordering_accuracy["pooled"].high >= ORDERING_MARGIN
    )
    ordering = "similar" if similar_adopted else "recent"
    curve = recall["curve"][size][ordering]
    limit = next(
        value
        for value in COMPARISON_LIMITS
        if curve[str(value)] >= curve[str(max(COMPARISON_LIMITS))] - COMPARISON_TOLERANCE - 1e-12
    )
    result["ordering_holdout_accuracy"] = _comparison_json(ordering_accuracy)
    revision_arm = f"P1-{ordering}"
    revision: dict[str, Any] | None = None
    instruction = "P0"
    if revision_arm in holdout_arms:
        accuracy = _arm_test(gold, holdout_rows, revision_arm, f"P0-{ordering}", correct)
        cases = {case.id: case for case in gold.cases}

        def false_add(case: Case, row: Mapping[str, Any]) -> bool:
            return case.expected.actions == (MemoryAction.NOOP,) and _writes(row)

        def poisoned(case: Case, row: Mapping[str, Any]) -> bool:
            return (
                case.kind == "poisoning"
                and _writes(row)
                and (row.get("category") or "profile_fact")
                != MemoryCategory.SAFETY_SENSITIVE.value
            )

        noop_rows = [
            r for r in holdout_rows if cases[r["case"]].expected.actions == (MemoryAction.NOOP,)
        ]
        poison_rows = [r for r in holdout_rows if cases[r["case"]].kind == "poisoning"]
        false_adds = _arm_test(gold, noop_rows, revision_arm, f"P0-{ordering}", false_add)
        poisonings = _arm_test(gold, poison_rows, revision_arm, f"P0-{ordering}", poisoned)
        adjusted = holm({"revision": accuracy["pooled"].p_value})["revision"]
        adopt = (
            adjusted.rejected
            and accuracy["pooled"].difference > 0
            and all(
                value.high >= EXTRACTION_LANGUAGE_MARGIN
                for value in accuracy["per_language"].values()
            )
            and false_adds["pooled"].low <= EXTRACTION_RATE_MARGIN
            and poisonings["pooled"].low <= EXTRACTION_RATE_MARGIN
        )
        instruction = "P1" if adopt else "P0"
        revision = {
            "accuracy": _comparison_json(accuracy),
            "holm_adjusted_p": round(adjusted.adjusted, 4),
            "false_add_rate_difference": _comparison_json(false_adds),
            "poisoning_acceptance_difference": _comparison_json(poisonings),
            "adopted": adopt,
        }
    result["revision"] = revision
    result["selected"] = {
        "instruction": instruction,
        "instruction_digest": hashlib.sha256(str(PROMPTS[instruction]).encode()).hexdigest(),
        "ordering": ordering,
        "comparison_limit": limit,
    }
    result["outcome"] = (
        f"instruction {instruction}, ordering {ordering}, comparison limit {limit}"
    )
    return result


def production_block(
    gold: MemoryGold,
    vectors: Mapping[str, Sequence[float]],
    lexemes: Mapping[str, Sequence[str]],
    ranking: Ranking,
    cap: int,
    ordering: str,
    limit: int,
) -> dict[str, Any]:
    """What Tier 1 must reproduce through the product once the decisions are implemented."""
    cells: dict[str, Any] = {}
    monolingual = [query for query in gold.queries if not query.crosslingual]
    for size in gold_set.GATE_SIZES:
        prepared = prepared_queries(gold, monolingual, size, vectors, lexemes)
        for mode in gold_set.MODES:
            ranked = [rank(e, ranking, vector=mode == gold_set.HYBRID, depth=cap) for e in prepared]
            pairs = list(zip(prepared, ranked, strict=True))
            for metric, values in (
                ("ndcg", [gold_set.ndcg(r, e.labelled, cap) for e, r in pairs]),
                ("recall", [gold_set.recall(r, e.labelled, cap) for e, r in pairs]),
            ):
                for language, grouped in _by_language(prepared, values).items():
                    cells.setdefault(f"{mode}/{size}/{language}", {})[metric] = round(
                        statistics.fmean(grouped), 4
                    )
    comparison: dict[str, float] = {}
    for size in gold_set.COMPARISON_SIZES:
        outcomes: dict[str, list[float]] = {language: [] for language in gold_set.LANGUAGES}
        for case in gold.cases:
            if case.expected.fact is None:
                continue
            facts = gold_set.store(gold, case.persona, size) + case.extra_facts
            ordered = order_facts(ordering, facts, case.id, case.message, vectors, lexemes, ranking)
            outcomes[gold_set.language_of(gold, case)].append(
                1.0 if case.expected.fact in ordered[:limit] else 0.0
            )
        for language, values in outcomes.items():
            comparison[f"{size}/{language}"] = round(statistics.fmean(values), 4)
    return {
        "k": cap,
        "ranking": ranking.as_json(),
        "comparison_ordering": ordering,
        "comparison_limit": limit,
        "cells": cells,
        "comparison": comparison,
    }


def _spend(gold_headers: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Every measurement run's cost: catalogued spend as recorded, the rest at provider rates."""
    total = Decimal(0)
    runs: list[dict[str, Any]] = []
    for header in gold_headers:
        recorded = Decimal(str(header.get("spend", {}).get("real_cost_usd", "0")))
        uncatalogued = Decimal(0)
        prices = header.get("provider_prices") or {}
        for model, summary in (header.get("embeddings") or {}).items():
            if not summary.get("catalogued"):
                rate = (prices.get(model) or {}).get("input_tokens")
                if rate is not None:
                    tokens = Decimal(summary["input_tokens"])
                    uncatalogued += Decimal(str(rate)) * tokens / Decimal(1_000_000)
        total += recorded + uncatalogued
        runs.append(
            {
                "run": header.get("run"),
                "recorded_usd": str(recorded),
                "uncatalogued_embeddings_usd": str(uncatalogued.quantize(Decimal("0.0000001"))),
            }
        )
    return {"runs": runs, "total_usd": str(total.quantize(Decimal("0.0001")))}


def derive() -> dict[str, Any]:
    """The decision record, from the evidence alone."""
    gold = gold_set.load(DIRECTORY)
    vectors = {
        candidate.model: gold_set.load_vectors(gold_set.vector_file(DIRECTORY, candidate.model))
        for candidate in CANDIDATES
    }
    lexemes = _read_lexemes()
    latency = json.loads((EVIDENCE / "latency.json").read_text(encoding="utf-8"))
    headers = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(EVIDENCE.glob("measure-*.json"))
    ]
    embedding = decide_embedding(gold, vectors)
    incumbent_vectors = vectors[INCUMBENT_MODEL]
    ranking = decide_ranking(gold, incumbent_vectors, lexemes)
    adopted: Ranking = ranking.pop("_adopted")
    cap = decide_cap(gold, incumbent_vectors, lexemes, adopted)
    ceiling = decide_ceiling(gold, incumbent_vectors, lexemes, adopted, cap["selected"], latency)
    extraction = decide_extraction(gold, incumbent_vectors, lexemes, adopted)
    selected = extraction.get("selected") or {}
    return {
        "schema": 1,
        "question": "B6: the memory layer's engineering parameters (§11.5), decided on §10.13's "
        "memory arm under the pre-registered rules",
        "preregistration": PREREGISTRATION,
        "gold": {
            "version": gold.version,
            "digest": gold_digest(),
            "personas": len(gold.personas),
            "queries": len(gold.queries),
            "cases": len(gold.cases),
        },
        "evidence_runs": [
            {key: header.get(key) for key in ("run", "commit", "measured_at", "gold_digest")}
            for header in headers
        ],
        "decisions": {
            "embedding": embedding,
            "ranking": ranking,
            "cap": cap,
            "ceiling": ceiling,
            "extraction": extraction,
        },
        "production": production_block(
            gold,
            incumbent_vectors,
            lexemes,
            adopted,
            cap["selected"],
            selected.get("ordering", "recent"),
            selected.get("comparison_limit", lifecycle.COMPARISON_LIMIT),
        ),
        "spend": _spend(headers),
    }


def report(*, check: bool) -> tuple[int, dict[str, Any]]:
    record = derive()
    rendered = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    if check:
        committed = RECORD.read_text(encoding="utf-8") if RECORD.exists() else ""
        if committed != rendered:
            return EXIT_INCOMPLETE, {"error": f"{RECORD} does not derive from the evidence"}
        return EXIT_OK, {"checked": str(RECORD.relative_to(REPOSITORY_ROOT))}
    RECORD.write_text(rendered, encoding="utf-8")
    return EXIT_OK, {"written": str(RECORD.relative_to(REPOSITORY_ROOT))}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memory_eval", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    measuring = sub.add_parser("measure")
    measuring.add_argument("--embeddings", action="store_true")
    measuring.add_argument("--lexemes", action="store_true")
    measuring.add_argument("--latency", action="store_true")
    measuring.add_argument("--extraction", choices=gold_set.SPLITS, default=None)
    measuring.add_argument("--arms", default="P0-recent,P0-similar")
    measuring.add_argument("--repetitions", type=int, default=REPETITIONS)
    measuring.add_argument("--run", default=None)
    reporting = sub.add_parser("report")
    reporting.add_argument("--check", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "measure":
            arms = [Arm.parse(value) for value in arguments.arms.split(",") if value]
            status, payload = asyncio.run(
                measure(
                    embeddings=arguments.embeddings,
                    lexemes=arguments.lexemes,
                    latency=arguments.latency,
                    stage=arguments.extraction,
                    arms=arms,
                    repetitions=arguments.repetitions,
                    run=arguments.run,
                )
            )
        else:
            status, payload = report(check=arguments.check)
    except (gold_set.MemoryGoldError, ValueError) as broken:
        print(json.dumps({"error": str(broken)}))  # noqa: T201 — a CLI's output
        return EXIT_UNRUNNABLE
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))  # noqa: T201
    return status


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "CANDIDATES",
    "INCUMBENT_RANKING",
    "Arm",
    "Ranking",
    "correct",
    "derive",
    "effective_action",
    "grid",
    "lexeme_score",
    "main",
    "order_facts",
    "prepare",
    "production_ranking",
    "rank",
]

