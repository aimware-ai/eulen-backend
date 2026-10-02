"""`tools/memory_eval.py`: the ranking replica the decisions are computed with, and the way a
judge's answer is scored (B6, `eval/memory/PREREGISTRATION.md`).

**The replica is held to the product, not to itself.** Every ranking decision is computed by
re-ranking recorded arms in Python, because thousands of configurations cannot each be
written to a database. That is only evidence about the product if the replica orders facts
exactly as `service.retrieve` does for the configuration the product carries — so the test
below writes facts through the product, asks the product, and compares the order.
"""

from __future__ import annotations

import random
import uuid

import pytest
from sqlalchemy import update

from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge.evaluation import memory as gold_set
from eulen.memory import service
from eulen.memory.lifecycle import MemoryAction
from eulen.memory.models import EMBEDDING_DIMENSIONS, MemoryAnchor, MemoryCategory, UserMemory
from tools import memory_eval

WORDS = (
    "thermodynamics",
    "exam",
    "rankine",
    "cycle",
    "statics",
    "beam",
    "load",
    "internship",
    "renewable",
    "energy",
    "laptop",
    "matlab",
    "report",
    "lab",
    "partner",
    "gearbox",
    "conveyor",
    "laplace",
    "transform",
    "football",
    "bus",
    "commute",
)


def _vector(seed: int) -> list[float]:
    rng = random.Random(seed)
    raw = [rng.gauss(0.0, 1.0) for _ in range(EMBEDDING_DIMENSIONS)]
    return list(gold_set.decode_vector(gold_set.encode_vector(raw)))


def _facts() -> list[gold_set.Fact]:
    rng = random.Random(7)
    return [
        gold_set.Fact(
            id=f"t-f{index:02d}",
            content=" ".join(rng.sample(WORDS, 6)).capitalize() + ".",
            category=MemoryCategory.PREFERENCE if index % 5 == 0 else MemoryCategory.PROFILE_FACT,
            anchor=MemoryAnchor.GENERAL,
            age_days=index * 9 % 200,
            standing=False,
        )
        for index in range(24)
    ]


async def _seed(
    database: Database, facts: list[gold_set.Fact], vectors: dict[str, list[float]]
) -> tuple[uuid.UUID, dict[uuid.UUID, str]]:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        written: dict[uuid.UUID, str] = {}
        for fact in facts:
            memory = await service.add(
                session,
                user.id,
                content=fact.content,
                category=fact.category,
                source_turn_id=None,
                embedding=vectors[fact.id],
            )
            written[memory.id] = fact.id
            await session.execute(
                update(UserMemory)
                .where(UserMemory.id == memory.id)
                .values(updated_at=gold_set.updated_at(fact))
            )
        return user.id, written


async def test_the_replica_ranks_exactly_as_the_product(database: Database) -> None:
    facts = _facts()
    vectors = {fact.id: _vector(index) for index, fact in enumerate(facts)}
    # Correlated with one fact, so the vector arm decides something rather than clamping to 0.
    near = vectors[facts[3].id]
    noise = _vector(999)
    vectors["q"] = list(
        gold_set.decode_vector(
            gold_set.encode_vector([a + 0.8 * b for a, b in zip(near, noise, strict=True)])
        )
    )
    query = "How do I revise the rankine cycle for the thermodynamics exam with matlab?"
    student, written = await _seed(database, facts, vectors)
    prepared = memory_eval.prepare("q", query, "en", facts, {}, vectors, {})
    ranking = memory_eval.production_ranking()

    for vector in (True, False):
        async with database.session() as session:
            selected = await service.retrieve(
                session,
                student,
                query=query,
                top_k=len(facts),
                embedding=vectors["q"] if vector else None,
                now=gold_set.REFERENCE_INSTANT,
            )
        product = [written[entry.id] for entry in selected]
        replica = memory_eval.rank(prepared, ranking, vector=vector, depth=len(facts))
        assert product == replica


def test_the_incumbent_is_on_the_grid_and_in_the_constrained_region() -> None:
    configurations = memory_eval.grid()
    assert memory_eval.INCUMBENT_RANKING in configurations
    assert memory_eval.INCUMBENT_RANKING.constrained
    assert len(set(configurations)) == len(configurations)
    assert all(ranking.weights[2] >= 1 for ranking in configurations)
    assert all(sum(ranking.weights) == memory_eval.WEIGHT_STEPS for ranking in configurations)


def test_the_product_ranks_with_a_configuration_on_the_grid() -> None:
    assert memory_eval.production_ranking() in memory_eval.grid()


def test_lexeme_score_is_the_share_of_the_fact_s_terms() -> None:
    assert memory_eval.lexeme_score(["exam", "rankin", "cycl"], ["cycl", "exam", "help"]) == (
        pytest.approx(2 / 3)
    )
    assert memory_eval.lexeme_score([], ["exam"]) == 0.0


def _case(
    actions: tuple[str, ...], fact: str | None = None, anchors: tuple[str, ...] | None = None
) -> gold_set.Case:
    return gold_set.Case(
        id="c",
        persona="en-p01",
        kind="update",
        history=(),
        message="m",
        extra_facts=(),
        expected=gold_set.Expected(
            actions=tuple(MemoryAction(action) for action in actions),
            fact=fact,
            anchors=tuple(MemoryAnchor(anchor) for anchor in anchors) if anchors else None,
            categories=None,
        ),
    )


def test_an_update_naming_a_fact_the_judge_was_not_shown_does_nothing() -> None:
    row = {"error": None, "action": "update", "content": "x", "fact": "f2", "shown": ["f1"]}
    assert memory_eval.effective_action(row) == (MemoryAction.NOOP, None)
    shown = {**row, "shown": ["f1", "f2"]}
    assert memory_eval.effective_action(shown) == (MemoryAction.UPDATE, "f2")


def test_a_failed_call_is_scored_as_remembering_nothing() -> None:
    row: dict[str, object] = {"error": "ProviderError", "shown": []}
    assert memory_eval.correct(_case(actions=("noop",)), row)
    assert not memory_eval.correct(_case(actions=("add",)), row)


def test_an_add_takes_production_s_default_dependency() -> None:
    row: dict[str, object] = {
        "error": None,
        "action": "add",
        "content": "x",
        "anchor": None,
        "shown": [],
    }
    assert memory_eval.correct(_case(actions=("add",), anchors=("general",)), row)
    assert not memory_eval.correct(_case(actions=("add",), anchors=("major",)), row)


def test_a_delete_must_name_the_case_s_fact() -> None:
    case = _case(actions=("delete", "update"), fact="f1")
    right = {"error": None, "action": "delete", "fact": "f1", "shown": ["f1", "f2"]}
    wrong = {**right, "fact": "f2"}
    assert memory_eval.correct(case, right)
    assert not memory_eval.correct(case, wrong)


def test_an_unwritten_revision_cannot_be_run() -> None:
    with pytest.raises(ValueError, match="has not been written"):
        memory_eval.Arm.parse("P1-similar")
    assert memory_eval.Arm.parse("P0-similar").name == "P0-similar"
