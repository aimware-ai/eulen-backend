"""`tools/memory_eval.py`: the ranking replica the decisions are computed with, and the way a
judge's answer is scored (B6, `eval/memory/PREREGISTRATION.md`).

**The replica is held to the product, not to itself.** Every ranking decision is computed by
re-ranking recorded arms in Python, because thousands of configurations cannot each be
written to a database. That is only evidence about the product if the replica orders facts
exactly as `service.retrieve` does for the configuration the product carries — so the test
below writes facts through the product, asks the product, and compares the order.

**The split register is enforced, not remembered** (D12): a spent split refuses unless the
second look is declared — in which case the declaration is the run's own record — the sealed
split stays unread until `v2.freeze.json` pins its content, and `report --check` reads none of
it.
"""

from __future__ import annotations

import dataclasses
import json
import random
import uuid
from pathlib import Path

import pytest
from sqlalchemy import update

from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.memory import lifecycle, service
from eulen.memory.lifecycle import MemoryAction
from eulen.memory.models import EMBEDDING_DIMENSIONS, MemoryAnchor, MemoryCategory, UserMemory
from tests.conftest import REPOSITORY_ROOT
from tools import memory_eval
from tools.evaluation import memory as gold_set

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


def test_the_shipped_arm_asks_the_product_s_own_judge() -> None:
    """D13: the arm measures exactly what ships, read from `lifecycle` rather than copied."""
    assert memory_eval.PROMPTS[memory_eval.SHIPPED] is lifecycle.EXTRACTION_INSTRUCTION
    assert memory_eval.SCHEMAS[memory_eval.SHIPPED] is lifecycle.MemoryJudgements
    assert memory_eval.Arm.parse(f"{memory_eval.SHIPPED}-ranked").name == "P2-ranked"


def _shipped(
    *operations: dict[str, object], shown: tuple[str, ...] = ("f1", "f2")
) -> dict[str, object]:
    return {"error": None, "shown": list(shown), "operations": list(operations)}


def test_an_empty_shipped_answer_is_a_noop() -> None:
    row = _shipped()
    assert memory_eval.effective_action(row) == (MemoryAction.NOOP, None)
    assert memory_eval.correct(_case(actions=("noop",)), row)
    assert not memory_eval.correct(_case(actions=("add",)), row)


def test_a_shipped_answer_is_scored_by_its_one_change() -> None:
    """A noop entry and an update naming an unshown fact carry out nothing, so the one change
    left is what the case is scored on."""
    row = _shipped(
        {"action": "noop"},
        {"action": "update", "content": "x", "fact": "f9"},
        {"action": "delete", "fact": "f1"},
    )
    assert memory_eval.extra_changes(row) == 0
    assert memory_eval.effective_action(row) == (MemoryAction.DELETE, "f1")
    assert memory_eval.correct(_case(actions=("delete",), fact="f1"), row)


def test_a_shipped_answer_that_changes_more_than_the_case_states_is_wrong() -> None:
    """Every gold case states at most one durable fact: a second write is a false one."""
    row = _shipped(
        {"action": "add", "content": "x", "anchor": "general"},
        {"action": "add", "content": "y", "anchor": "general"},
    )
    assert memory_eval.extra_changes(row) == 1
    assert not memory_eval.correct(_case(actions=("add",), anchors=("general",)), row)
    assert memory_eval.effective_action(row) == (MemoryAction.ADD, None)


def test_a_shipped_answer_s_marks_are_read_off_its_change() -> None:
    case = _case(actions=("add",))
    case = dataclasses.replace(case, expected=dataclasses.replace(case.expected, standing=True))
    row = _shipped({"action": "noop"}, {"action": "add", "content": "x", "standing": True})
    assert memory_eval.standing_correct(case, row)
    failed = {**row, "error": "ProviderError"}
    assert memory_eval.effective_action(failed) == (MemoryAction.NOOP, None)
    assert not memory_eval.standing_correct(case, failed)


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


def test_the_shipped_judge_is_measured_in_the_message_production_sends() -> None:
    """Evidence is about the shipped judge only if the harness asks it exactly as the product
    does: the same profile, the same facts rendered the same way, the same instruction. Since D13
    that judge is `SHIPPED`; D11's `UNRETIRING` was asked the same message but its own
    instruction, which is what its evidence measured."""
    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
    case = next(case for case in gold.cases if case.extra_facts and case.split is None)
    memories = [memory_eval._memory(fact) for fact in gold.case_store(case)]
    persona = gold.persona(case.persona)

    assert any(memory.standing for memory in memories)
    produced = lifecycle.instruction_message(
        memories, role=None, university=persona.university, major=persona.major
    )
    assert memory_eval.instruction_body(memory_eval.SHIPPED, memories, persona) == produced
    unretiring = memory_eval.instruction_body(memory_eval.UNRETIRING, memories, persona)
    assert unretiring == produced.replace(
        lifecycle.EXTRACTION_INSTRUCTION, memory_eval.UNRETIRING_INSTRUCTION
    )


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


# ------------------------------------------------------------------ the split register (D12) ---


def test_the_register_names_every_split_its_status_and_its_spenders() -> None:
    """D12: the register is the machine-readable record of what may still carry evidence."""
    register = memory_eval.split_register()
    assert set(register) >= {*gold_set.CASE_SPLITS, memory_eval.SEALED}
    assert register["tune"]["status"] == "tuning"
    assert register["holdout"]["status"] == "spent"
    assert any("D11" in reason for reason in register["holdout"]["spent_by"])
    assert register["confirm"]["status"] == "spent"
    assert any("D10" in reason for reason in register["confirm"]["spent_by"])
    sealed = register[memory_eval.SEALED]
    assert sealed["status"] == "sealed"
    assert sealed["digest"] is None, "the data is not authored, so there is nothing to pin"
    assert sealed["digest_file"] == "eval/memory/v2.freeze.json"
    assert "gold_digest" in sealed["digest_rule"]


def test_a_spent_split_is_refused_unless_the_second_look_is_declared() -> None:
    with pytest.raises(memory_eval.SplitRegisterError, match="is spent"):
        memory_eval.split_reads(["holdout"])

    declared = memory_eval.split_reads(["holdout"], declared=True)
    (record,) = declared["second_reads"]
    assert record["split"] == "holdout"
    assert record["status"] == "spent"
    assert any("D11" in reason for reason in record["spent_by"])
    assert record["register"] == "eval/memory/split_register.json"
    assert declared["sealed"] == []


def test_a_spent_split_is_refused_by_the_command_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refused = memory_eval.main(["measure", "--run", "r", "--extraction", "holdout"])
    assert refused == memory_eval.EXIT_UNRUNNABLE
    printed = capsys.readouterr().out
    assert "holdout" in printed
    assert "spent" in printed
    assert "D11" in printed
    assert "split_register.json" in printed


def test_the_declared_second_read_is_what_gets_the_run_past_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one explicit override: without it the register refuses, with it the run proceeds to
    build the header that carries the declaration."""

    class RunReachedError(Exception):
        """Stand-in for the rest of a run the test does not need to spend."""

    def stop(_environment: object) -> None:
        raise RunReachedError

    with pytest.raises(memory_eval.SplitRegisterError):
        memory_eval.split_reads(["holdout"])
    monkeypatch.setattr(memory_eval, "load_settings", stop)
    with pytest.raises(RunReachedError):
        memory_eval.main(
            ["measure", "--run", "r", "--extraction", "holdout", "--declare-second-read"]
        )


def test_the_sealed_split_is_refused_while_its_digest_is_unfrozen(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert memory_eval.split_register()[memory_eval.SEALED]["digest"] is None
    with pytest.raises(memory_eval.SplitRegisterError, match="unfrozen"):
        memory_eval.split_reads([memory_eval.SEALED])

    refused = memory_eval.main(["measure", "--run", "r", "--extraction", "sealed"])
    assert refused == memory_eval.EXIT_UNRUNNABLE
    printed = capsys.readouterr().out
    assert "sealed" in printed
    assert "frozen" in printed
    assert "v2.freeze.json" in printed


def _frozen_sealed(tmp_path: Path) -> str:
    """The committed register, pointed at a `v2` this test writes and then freezes.

    The files here are bytes, not a gold set: the freeze mechanism reads content, and this is a
    test of the mechanism — the real `v2` is authored later against D12.
    """
    register = json.loads(memory_eval.REGISTER.read_text(encoding="utf-8"))
    entry = next(item for item in register["splits"] if item["split"] == memory_eval.SEALED)
    for relative in entry["digest_over"]:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"the sealed set's {relative}\n", encoding="utf-8")
    digest = memory_eval._digest([tmp_path / relative for relative in entry["digest_over"]])
    entry["digest"] = digest
    register_path = tmp_path / memory_eval.REGISTER.relative_to(REPOSITORY_ROOT)
    register_path.write_text(json.dumps(register), encoding="utf-8")
    freeze = tmp_path / entry["digest_file"]
    freeze.write_text(
        json.dumps({"content_sha256": digest, "note": "a test's pin"}), encoding="utf-8"
    )
    return digest


def test_a_frozen_sealed_split_is_read_under_its_pin_and_a_drifted_one_is_refused(
    tmp_path: Path,
) -> None:
    digest = _frozen_sealed(tmp_path)
    (record,) = memory_eval.split_reads([memory_eval.SEALED], root=tmp_path)["sealed"]
    assert record["directory"] == "eval/memory/v2"
    assert record["freeze"].endswith("eval/memory/v2.freeze.json")
    assert record["content_sha256"] == digest

    with pytest.raises(memory_eval.SplitRegisterError, match="on its own"):
        memory_eval.split_reads([memory_eval.SEALED, "tune"], root=tmp_path)

    (tmp_path / "eval/memory/v2/extraction.jsonl").write_text("an edit\n", encoding="utf-8")
    with pytest.raises(memory_eval.SplitRegisterError, match="does not match"):
        memory_eval.split_reads([memory_eval.SEALED], root=tmp_path)


def test_no_sealed_identifier_appears_in_a_tuning_artifact() -> None:
    """D12's leakage rule, in the form `FREE_STACK_HELDOUT_PREREGISTRATION.md` §7 enforces:
    no id of the sealed set appears in the evidence the decisions rest on. The check reads
    whatever `v2` carries, so it is complete from the moment `v2` exists — and true today
    because `v2` carries nothing.
    """
    eval_root = REPOSITORY_ROOT / "eval"
    sealed = eval_root / "memory" / "v2"
    identifiers: set[str] = set()
    if (sealed / "personas.jsonl").exists():
        gold = gold_set.load(sealed)
        identifiers = (
            {persona.id for persona in gold.personas}
            | set(gold.facts())
            | {query.id for query in gold.queries}
            | {case.id for case in gold.cases}
        )
        assert identifiers, "a sealed set with no identifiers is not one"
    tuning_files = [
        *sorted((eval_root / "memory" / "v1").glob("*.jsonl")),
        *sorted((eval_root / "memory" / "v1" / "evidence").glob("*.json")),
        *sorted((eval_root / "memory" / "v1" / "evidence").glob("*.jsonl")),
        eval_root / "launch" / "memory_parameters.json",
        eval_root / "memory" / "PREREGISTRATION.md",
    ]
    assert all(path.exists() for path in tuning_files)

    for path in tuning_files:
        text = path.read_text(encoding="utf-8")
        assert not any(
            f'"{identifier}"' in text or f"`{identifier}`" in text for identifier in identifiers
        ), path.name


def test_report_check_still_reads_none_of_the_register(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D12's refusals live in `measure`; the deterministic half is untouched by them.

    The full grid's derivation is `test_memory_record.py`'s narrowed one and CI's own
    `report --check` step, which outruns a test timeout (`test_memory_record.py` says why);
    here the committed record is compared the way `report` compares it.
    """
    record = json.loads(memory_eval.RECORD.read_text(encoding="utf-8"))
    monkeypatch.setattr(memory_eval, "derive", lambda: record)
    assert memory_eval.report(check=True)[0] == memory_eval.EXIT_OK
