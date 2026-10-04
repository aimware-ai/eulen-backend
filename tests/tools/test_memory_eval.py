"""`tools/memory_eval.py`: the ranking replica the decisions are computed with, and the way a
judge's answer is scored (B6, `eval/memory/PREREGISTRATION.md`).

**The replica is held to the product, not to itself.** Every ranking decision is computed by
re-ranking recorded arms in Python, because thousands of configurations cannot each be
written to a database. That is only evidence about the product if the replica orders facts
exactly as `service.retrieve` does for the configuration the product carries — so the test
below writes facts through the product, asks the product, and compares the order.
"""

from __future__ import annotations

import dataclasses
import random
import uuid

import pytest
from sqlalchemy import update

from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge.evaluation import memory as gold_set
from eulen.memory import lifecycle, service
from eulen.memory.lifecycle import MemoryAction
from eulen.memory.models import EMBEDDING_DIMENSIONS, MemoryAnchor, MemoryCategory, UserMemory
from tests.conftest import REPOSITORY_ROOT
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


MODEL = "test/embedding-model"
LEXING = service.Lexing(english="english", arabic="arabic")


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
                embedding_model=MODEL,
                standing=fact.standing,
            )
            written[memory.id] = fact.id
            await session.execute(
                update(UserMemory)
                .where(UserMemory.id == memory.id)
                .values(updated_at=gold_set.updated_at(fact))
            )
        return user.id, written


async def test_the_replica_selects_exactly_as_the_product(database: Database) -> None:
    """The replica the decisions are computed with, held to `service.retrieve`: the same
    standing facts first, then the same ranked facts in the same order, with and without the
    query's vector — lexemes from Postgres, cosine from pgvector."""
    facts = _facts()
    facts[2] = dataclasses.replace(facts[2], standing=True)
    facts[9] = dataclasses.replace(facts[9], standing=True)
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
    async with database.session() as session:
        terms = await service._lexemes(session, [fact.content for fact in facts] + [query], LEXING)
    lexemes = {fact.id: sorted(found) for fact, found in zip(facts, terms, strict=False)}
    lexemes["q"] = sorted(terms[-1])
    prepared = memory_eval.prepare(
        "q",
        query,
        "en",
        facts,
        {},
        vectors,
        lexemes,
        frozenset(fact.id for fact in facts if fact.standing),
    )
    ranking = memory_eval.production_ranking()
    top_k = 10

    for vector in (True, False):
        async with database.session() as session:
            selected = await service.retrieve(
                session,
                student,
                query=query,
                top_k=top_k,
                lexing=LEXING,
                embedding=vectors["q"] if vector else None,
                embedding_model=MODEL if vector else None,
                now=gold_set.REFERENCE_INSTANT,
            )
        product = [written[entry.id] for entry in selected]
        replica = memory_eval.selection(prepared, ranking, vector=vector, top_k=top_k)
        assert product == replica
        assert [entry.standing for entry in selected[:2]] == [True, True]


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


def test_an_unknown_arm_cannot_be_run() -> None:
    with pytest.raises(ValueError, match="unknown arm"):
        memory_eval.Arm.parse("P9-similar")
    assert memory_eval.Arm.parse("P1-similar").name == "P1-similar"


def test_the_revision_s_standing_mark_is_scored_on_adds_only() -> None:
    case = _case(actions=("add",))
    case = dataclasses.replace(case, expected=dataclasses.replace(case.expected, standing=True))
    marked: dict[str, object] = {
        "error": None,
        "action": "add",
        "content": "x",
        "standing": True,
        "shown": [],
    }
    assert memory_eval.standing_correct(case, marked)
    assert not memory_eval.standing_correct(case, {**marked, "standing": False})
    assert not memory_eval.standing_correct(case, {**marked, "content": None})


def test_the_incumbent_arms_are_asked_the_incumbent_schema() -> None:
    """D5: P1's new field must not change what the incumbent arms are asked."""
    assert "applies_to_every_answer" not in memory_eval.IncumbentJudgement.model_fields
    assert "applies_to_every_answer" in memory_eval.RevisedJudgement.model_fields


def test_only_the_marked_arm_shows_which_facts_the_profile_contradicts() -> None:
    """D10: P1d is P1c with the contradicted facts marked, and nothing else."""
    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
    case = next(case for case in gold.cases if case.split == gold_set.CONFIRM)
    memories = [memory_eval._memory(fact) for fact in gold.case_store(case)]
    contradicted = memory_eval.contradicting(
        memories, gold_set.reference_names(gold), gold_set.held_context(gold, case.persona)
    )
    persona = gold.persona(case.persona)

    assert memory_eval._memory(case.extra_facts[0]).id in contradicted
    marked = memory_eval.instruction_body("P1d", memories, persona, contradicted)
    unmarked = memory_eval.instruction_body("P1c", memories, persona, contradicted)
    assert marked.count(memory_eval.CONTRADICTED) == len(contradicted)
    assert memory_eval.CONTRADICTED not in unmarked
    assert marked.replace(memory_eval.CONTRADICTED, "") == unmarked
    assert memory_eval.SCHEMAS["P1d"] is memory_eval.SCHEMAS["P1c"]


def test_the_shipped_revision_is_measured_in_the_message_production_sends() -> None:
    """D11's evidence is about the shipped judge only if the harness asked it exactly as the
    product does: the same profile, the same facts rendered the same way, the same instruction."""
    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
    case = next(case for case in gold.cases if case.extra_facts and case.split is None)
    memories = [memory_eval._memory(fact) for fact in gold.case_store(case)]
    persona = gold.persona(case.persona)

    assert any(memory.standing for memory in memories)
    produced = lifecycle.instruction_message(
        memories, university=persona.university, major=persona.major
    )
    assert memory_eval.instruction_body(memory_eval.UNRETIRING, memories, persona) == produced


def test_p1e_is_p1c_without_the_retirement_sentence() -> None:
    """D11 changes one thing in the instruction, and the schema not at all."""
    assert memory_eval.AMENDED_INSTRUCTION.count(memory_eval.RETIREMENT) == 1
    assert memory_eval.RETIREMENT not in memory_eval.UNRETIRING_INSTRUCTION
    assert "Never remember either as a fact." in memory_eval.UNRETIRING_INSTRUCTION
    assert len(memory_eval.UNRETIRING_INSTRUCTION) == len(memory_eval.AMENDED_INSTRUCTION) - len(
        memory_eval.RETIREMENT
    )
    assert memory_eval.SCHEMAS["P1e"] is memory_eval.SCHEMAS["P1c"]


def test_the_ranked_comparison_set_is_the_similar_one_without_named_facts() -> None:
    """D11's ordering is D8's minus the facts it added for the judge to retire."""
    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
    case = next(case for case in gold.cases if case.kind == "stale_profile")
    facts = gold.case_store(case)
    ranking = memory_eval.production_ranking()
    lexemes = memory_eval._read_lexemes()
    args = (5, None, lexemes, ranking)

    similar = memory_eval.shown_facts(gold, case, facts, "similar", *args)
    ranked = memory_eval.shown_facts(gold, case, facts, "ranked", *args)

    assert ranked == similar[:5]
    assert case.extra_facts[0].id in similar
    assert len(ranked) == 5


def test_the_command_line_takes_several_splits_and_refuses_an_unknown_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refused = memory_eval.main(
        ["measure", "--run", "r", "--extraction", "tune,nowhere", "--arms", "P1e-ranked"]
    )
    assert refused == memory_eval.EXIT_UNRUNNABLE
    assert "nowhere" in capsys.readouterr().out
