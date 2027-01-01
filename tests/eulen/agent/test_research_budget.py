"""Deep Research's hidden budgets (§14.4): per-run and per-round semantics, hard ceilings, fair
round-robin merging, and no evidence that is hidden from the model or silently cut (F3 of the
agentic-boundary audit).

Retrieval is replaced at `retrieval.descend` by a table of ranked passages per query, so what is
pinned is this module's own arithmetic and nothing about a database.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from eulen.accounts.ledger import Purpose
from eulen.agent import research_tools
from eulen.agent.research_tools import (
    SEARCH_TOOL_NAME,
    ResearchBudget,
    SearchContext,
    build_search_tool,
)
from eulen.agent.toolloop import ToolRunSet, run_tool_loop
from eulen.inference.wire import Message
from eulen.knowledge import passages, retrieval, sources
from eulen.knowledge.passages import Passage
from eulen.knowledge.retrieval import Grounding
from eulen.knowledge.sources import SourceKind
from tests.eulen.agent.test_toolloop import _call, _completion, _ScriptedTurn


def _passage(label: str, *, size: int = 300, document: uuid.UUID | None = None) -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=document or uuid.uuid4(),
        document_title=f"Title {label}",
        text=f"{label}: " + ("lorem ipsum " * 60)[:size],
        disclosure="Course material",
        score=1.0,
    )


class _Index:
    """Ranked passages per query, served in place of the retrieval hierarchy."""

    def __init__(self, table: dict[str, list[Passage]]) -> None:
        self.table = table
        self.asked: list[str] = []
        self.languages: list[str] = []
        self.failing: set[str] = set()

    async def descend(self, registry: Any, *, request: Any, **_: Any) -> Grounding:
        self.asked.append(request.query)
        self.languages.append(request.language)
        if request.query in self.failing:
            raise RuntimeError("the hierarchy failed")
        return Grounding(passages=tuple(self.table.get(request.query, [])))


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch) -> _Index:
    holder = _Index({})
    monkeypatch.setattr(retrieval, "descend", holder.descend)
    return holder


KNOWLEDGE: Any = SimpleNamespace(registry=object(), budget=lambda: None)
CONTEXT = SearchContext(
    user_id=uuid.uuid4(),
    thread_id=None,
    typed="cells",
    language="en",
    university_id=None,
    major_id=None,
    descent_seconds=1.0,
)


async def test_each_parallel_query_uses_its_own_language(index: _Index) -> None:
    index.table = {"mitosis": [_passage("a")], "الخلية": [_passage("b")]}
    await research_tools.run_searches(
        [{"query": "mitosis"}, {"query": "الخلية"}],
        knowledge=KNOWLEDGE,
        context=CONTEXT,
        budget=_budget(),
    )
    assert index.asked == ["mitosis", "الخلية"]
    assert index.languages == ["en", "ar"]


def _budget(
    *,
    queries: int = 8,
    results: int = 30,
    characters: int = 20_000,
    rounds: int = 1,
    round_number: int = 1,
) -> ResearchBudget:
    budget = ResearchBudget(
        queries_remaining=queries,
        results_remaining=results,
        calls_remaining=20,
        round_characters=characters,
    )
    budget.begin_round(round_number, rounds)
    return budget


async def _search(budget: ResearchBudget, *queries: str) -> list[str]:
    return await research_tools.run_searches(
        [{"query": query} for query in queries], knowledge=KNOWLEDGE, context=CONTEXT, budget=budget
    )


# ------------------------------------------------------------------------ pacing ---


def test_a_round_gets_its_fair_share_of_what_the_run_has_left() -> None:
    budget = ResearchBudget(
        queries_remaining=8, results_remaining=30, calls_remaining=20, round_characters=1000
    )
    allowances: list[int] = []
    for number in range(1, 7):
        budget.begin_round(number, 6 - number + 1)
        allowances.append(budget.round_queries_remaining)
        budget.queries_remaining -= budget.round_queries_remaining  # a round that uses it all

    assert allowances == [2, 2, 1, 1, 1, 1]
    assert budget.queries_remaining == 0


def test_an_allowance_a_round_did_not_use_passes_to_the_rounds_after_it() -> None:
    budget = ResearchBudget(
        queries_remaining=8, results_remaining=30, calls_remaining=20, round_characters=1000
    )
    budget.begin_round(1, 6)
    assert budget.round_queries_remaining == 2  # and the round spends none of it

    budget.begin_round(2, 5)
    assert budget.round_queries_remaining == 2
    budget.begin_round(5, 2)
    assert budget.round_queries_remaining == 4
    budget.begin_round(6, 1)
    assert budget.round_queries_remaining == 8


def test_a_round_never_gets_more_than_the_run_has_left() -> None:
    budget = ResearchBudget(
        queries_remaining=1, results_remaining=2, calls_remaining=20, round_characters=1000
    )

    budget.begin_round(1, 1)

    assert (budget.round_queries_remaining, budget.round_results_remaining) == (1, 2)
    assert budget.exhausted is False
    budget.queries_remaining = 0
    assert budget.exhausted is True


def test_the_character_budget_is_per_round_and_refills() -> None:
    budget = _budget(characters=500, rounds=2)
    budget.round_characters_remaining = 3

    budget.begin_round(2, 1)

    assert budget.round_characters_remaining == 500


async def test_the_first_round_cannot_spend_the_whole_runs_allowance(index: _Index) -> None:
    """Six rounds over eight queries: round one may run two, and says so to a third rather than
    leaving every later round to be told the budget is gone."""
    budget = _budget(queries=8, rounds=6)

    answers = await _search(budget, "a", "b", "c", "d")

    assert answers[2] == research_tools.ROUND_ALLOWANCE_USED
    assert answers[3] == research_tools.ROUND_ALLOWANCE_USED
    assert index.asked == ["a", "b"]
    assert budget.queries_remaining == 6  # six left for the five rounds that follow


# ----------------------------------------------------------------- the merge ---


async def test_results_are_dealt_out_one_passage_per_query_in_rank_order(index: _Index) -> None:
    first = [_passage(f"a{n}") for n in range(1, 5)]
    second = [_passage(f"b{n}") for n in range(1, 5)]
    index.table = {"a": first, "b": second}
    budget = _budget(queries=2, results=4, rounds=1)

    answers = await _search(budget, "a", "b")

    # Four results between two queries: two each, best first — not four from the first query.
    assert [p.text for p in first[:2]] == [p.text for p in first if p.text in answers[0]]
    assert [p.text for p in second[:2]] == [p.text for p in second if p.text in answers[1]]
    assert first[2].text not in answers[0]
    assert len(budget.gathered) == 4
    assert budget.results_remaining == 0


async def test_the_query_listed_first_does_not_take_the_whole_round(index: _Index) -> None:
    index.table = {"a": [_passage(f"a{n}") for n in range(1, 7)], "b": [_passage("b1")]}
    budget = _budget(queries=8, results=30, characters=3_000, rounds=1)

    answers = await _search(budget, "a", "b")

    assert "b1:" in answers[1]
    assert len(budget.gathered) >= 2


async def test_a_passage_two_queries_both_found_is_shown_once(index: _Index) -> None:
    shared = _passage("shared")
    index.table = {"a": [shared, _passage("a2")], "b": [shared, _passage("b2")]}
    budget = _budget()

    answers = await _search(budget, "a", "b")

    assert sum(shared.text in answer for answer in answers) == 1
    assert list(budget.gathered).count(shared.chunk_id) == 1


async def test_a_small_lower_ranked_passage_never_takes_the_place_of_one_that_did_not_fit(
    index: _Index,
) -> None:
    big, small = _passage("big", size=600), _passage("small", size=20)
    index.table = {"a": [big, small]}
    room = research_tools.BLOCK_OVERHEAD + research_tools.passage_cost(big) - 1
    budget = _budget(characters=room)

    answers = await _search(budget, "a")

    assert answers == [research_tools.ROUND_ROOM_USED]
    assert budget.gathered == {}


async def test_every_query_that_found_something_gets_a_first_passage_if_the_round_has_room(
    index: _Index,
) -> None:
    """A fair share smaller than one passage must not be a way to show a query nothing."""
    index.table = {f"q{n}": [_passage(f"q{n}")] for n in range(4)}
    cost = research_tools.BLOCK_OVERHEAD + research_tools.passage_cost(
        next(iter(index.table.values()))[0]
    )
    budget = _budget(queries=8, results=30, characters=cost * 4 + 10, rounds=1)

    answers = await _search(budget, "q0", "q1", "q2", "q3")

    assert all(f"q{n}:" in answers[n] for n in range(4))


# --------------------------------------------------- no hidden, no cut evidence ---


async def test_what_is_collected_is_exactly_what_the_model_was_shown(index: _Index) -> None:
    passages_found = [_passage(f"p{n}", size=400) for n in range(6)]
    index.table = {"a": passages_found}
    cost = research_tools.BLOCK_OVERHEAD + sum(
        research_tools.passage_cost(p) for p in passages_found[:3]
    )
    budget = _budget(queries=1, characters=cost + 5)

    [answer] = await _search(budget, "a")

    shown = [p for p in passages_found if p.text in answer]
    assert len(shown) == 3
    assert set(budget.gathered) == {p.chunk_id for p in shown}
    # Whole passages: every character of each one is in the result.
    assert all(p.text in answer for p in shown)
    assert len(answer) <= cost + 5


async def test_a_result_is_never_an_empty_string(index: _Index) -> None:
    index.table = {"a": [_passage("a1")]}
    budget = _budget(queries=2, results=1, characters=20_000, rounds=1)

    answers = await _search(budget, "a", "b", "c", "")

    assert all(answers)
    assert answers[0] != ""
    assert answers[3] == research_tools.EMPTY_QUERY_NOTICE


async def test_a_search_that_failed_says_so_and_the_others_still_answer(index: _Index) -> None:
    index.table = {"b": [_passage("b1")]}
    index.failing = {"a"}
    budget = _budget()

    answers = await _search(budget, "a", "b")

    assert answers[0] == research_tools.SEARCH_FAILED
    assert "b1:" in answers[1]
    assert budget.queries_remaining == 6  # the failed one was asked, and is spent


async def test_a_search_ended_while_its_evidence_is_checked_may_be_made_again(
    index: _Index,
) -> None:
    index.table = {"mitosis": [_passage("a")]}
    budget = _budget()

    async def ended(_: Any) -> set[uuid.UUID]:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await research_tools.run_searches(
            [{"query": "mitosis"}],
            knowledge=KNOWLEDGE,
            context=replace(CONTEXT, withdrawn=ended),
            budget=budget,
        )

    assert "a:" in (await _search(budget, "mitosis"))[0]


async def test_a_search_with_nothing_found_is_not_the_same_notice_as_one_with_no_room(
    index: _Index,
) -> None:
    index.table = {"b": [_passage("b1")]}
    budget = _budget()

    answers = await _search(budget, "a", "b")

    assert "b1:" not in answers[0]
    assert answers[0]
    assert answers[0] not in {research_tools.ROUND_ROOM_USED, research_tools.ALREADY_FOUND}


# ---------------------------------------------------------- sequential fairness ---


async def test_calls_that_arrive_one_per_turn_are_held_to_an_equal_share(index: _Index) -> None:
    index.table = {
        "a": [_passage(f"a{n}") for n in range(1, 7)],
        "b": [_passage(f"b{n}") for n in range(1, 7)],
    }
    budget = _budget(queries=8, results=4, rounds=1)
    budget.round_queries_remaining = 2

    [first] = await _search(budget, "a")
    [second] = await _search(budget, "b")

    # Four results, two queries: the first call may not take all four.
    assert "a2:" in first and "a3:" not in first
    assert "b1:" in second and "b2:" in second


# ------------------------------------------------------------------ the ceilings ---


async def test_the_run_never_shows_more_than_its_result_budget_across_rounds(
    index: _Index,
) -> None:
    index.table = {f"q{n}": [_passage(f"q{n}-{m}") for m in range(6)] for n in range(12)}
    budget = ResearchBudget(
        queries_remaining=8, results_remaining=12, calls_remaining=20, round_characters=20_000
    )
    for number in range(1, 7):
        budget.begin_round(number, 6 - number + 1)
        await _search(budget, f"q{number * 2}", f"q{number * 2 + 1}")

    assert len(budget.gathered) <= 12
    assert budget.results_remaining >= 0
    assert budget.queries_remaining >= 0
    assert budget.exhausted


async def test_a_spent_run_says_which_allowance_is_spent(index: _Index) -> None:
    out_of_queries = _budget(queries=0)
    out_of_results = _budget(results=0)

    assert await _search(out_of_queries, "a") == [research_tools.QUERY_BUDGET_EXHAUSTED]
    assert await _search(out_of_results, "a") == [research_tools.RESULT_BUDGET_EXHAUSTED]
    assert index.asked == []


# --------------------------------------------------------- the stop statistic's input ---


def test_the_stop_statistic_receives_the_passages_own_words_and_nothing_wrapped_around_them() -> (
    None
):
    document = uuid.uuid4()
    first, second = _passage("one", document=document), _passage("two", document=document)

    evidence = research_tools.evidence_of((first, second))

    assert [item.source for item in evidence] == [str(document), str(document)]
    assert evidence[0].text == f"{first.document_title}\n{first.text}"
    blob = " ".join(item.text for item in evidence)
    assert passages.CITATION_INSTRUCTION not in blob
    assert passages.GROUNDING_OPEN not in blob


def test_the_block_overhead_is_what_the_renderer_adds() -> None:
    sample = _passage("x")
    assert (
        len(passages.block([sample], evidence_only=True) or "") - len(passages.render([sample]))
        == research_tools.BLOCK_OVERHEAD
    )
    assert research_tools.BLOCK_OVERHEAD > 0


def test_a_retracted_papers_passage_pays_for_the_instruction_sent_with_it() -> None:
    """And a search that found none pays nothing for it."""
    sample = replace(_passage("x"), retracted=True)
    shown = passages.block([sample], evidence_only=True) or ""

    assert (
        len(shown)
        <= research_tools.BLOCK_OVERHEAD + research_tools.passage_cost(sample)
        <= len(shown) + 2
    )


# --------------------------------------------------------- a round of several tasks ---


def _wide(
    tasks: int = 3, *, queries: int = 8, results: int = 30, calls: int = 20
) -> ResearchBudget:
    budget = ResearchBudget(
        queries_remaining=queries,
        results_remaining=results,
        calls_remaining=calls,
        round_characters=20_000,
    )
    budget.begin_round(1, 6, tasks=tasks)
    return budget


def test_a_wide_round_takes_at_most_half_of_what_the_run_has_left() -> None:
    budget = _wide(3)
    assert (budget.round_queries_remaining, budget.round_results_remaining) == (4, 15)

    # One task is paced as a round always was.
    budget.begin_round(1, 6, tasks=1)
    assert (budget.round_queries_remaining, budget.round_results_remaining) == (2, 5)

    # A run with room to spare gives each task its two searches and no more.
    assert _wide(3, queries=24).round_queries_remaining == 6


@pytest.mark.parametrize("tasks", [1, 2, 3])
def test_the_shares_of_a_round_add_up_to_the_round(tasks: int) -> None:
    budget = _wide(tasks)
    shares = budget.split(tasks, rounds=6)
    assert sum(s.round_queries_remaining for s in shares) == budget.round_queries_remaining
    assert sum(s.round_results_remaining for s in shares) == budget.round_results_remaining
    assert sum(s.calls_remaining for s in shares) <= budget.calls_remaining
    assert all(s.round_queries_remaining >= 1 for s in shares)


def test_tasks_together_never_read_more_than_the_rounds_of_one_task_could() -> None:
    budget = _wide(3)
    big = [_passage(f"p{n}", size=700) for n in range(4)]
    budget.gathered = {p.chunk_id: p for p in big}
    spent = sum(research_tools.passage_cost(p) for p in big)

    shares = budget.split(3, rounds=1)

    assert sum(s.round_characters_remaining for s in shares) <= budget.round_characters - spent


async def test_tasks_share_what_the_run_may_spend_and_not_what_they_were_shown(
    index: _Index,
) -> None:
    shared = _passage("shared")
    index.table = {"a": [shared, _passage("a2")], "b": [shared, _passage("b2")]}
    budget = _wide(2)
    first, second = budget.split(2, rounds=6)

    # Neither can see the other's results, so a passage both found is shown to both.
    assert shared.text in (await _search(first, "a"))[0]
    assert shared.text in (await _search(second, "b"))[0]

    budget.absorb((first, second))
    assert budget.queries_remaining == 6
    assert budget.searches_this_round == 2
    # Three passages were found, whoever read them: three results are spent.
    assert len(budget.gathered) == 3
    assert budget.results_remaining == 27
    assert len(budget.round_evidence()) == 3


async def test_a_search_another_task_made_is_never_paid_for_again(index: _Index) -> None:
    found = _passage("found")
    index.table = {"mitosis phases": [found], "nothing": []}
    budget = _wide(1)
    [earlier] = budget.split(1, rounds=6)
    await _search(earlier, "mitosis phases", "nothing")
    budget.absorb([earlier])
    budget.begin_round(2, 5)
    [later] = budget.split(1, rounds=6)

    again, empty = await _search(later, "Mitosis  Phases", "nothing")

    assert index.asked == ["mitosis phases", "nothing"]
    # The later task never saw the passage, so it is shown; a dead end is said to be one.
    assert found.text in again
    assert empty == research_tools.ALREADY_SEARCHED
    budget.absorb([later])
    assert (budget.queries_remaining, budget.results_remaining) == (6, 29)
    assert budget.round_evidence() == ()  # nothing new was read


async def test_a_search_another_task_is_making_is_not_made_twice(index: _Index) -> None:
    budget = _wide(2)
    first, second = budget.split(2, rounds=6)
    first.asked["a"] = None  # in flight

    assert await _search(second, "a") == [research_tools.ALREADY_SEARCHED]
    assert index.asked == []


async def test_a_new_search_that_finds_only_known_passages_shows_them(index: _Index) -> None:
    known = _passage("known")
    index.table = {"a": [known], "b": [known, _passage("b2")], "c": [known]}
    budget = _wide(1)
    [earlier] = budget.split(1, rounds=6)
    await _search(earlier, "a")
    budget.absorb([earlier])
    budget.begin_round(2, 1)
    [later] = budget.split(1, rounds=6)

    with_new, only_known = await _search(later, "b", "c")

    assert "b2:" in with_new and known.text not in with_new
    assert known.text in only_known
    # And in the context that has now seen it, it is only pointed at.
    index.table["d"] = [known]
    assert await _search(later, "d") == [research_tools.ALREADY_FOUND]


async def test_a_search_that_failed_may_be_asked_again(index: _Index) -> None:
    index.table = {"a": [_passage("a1")]}
    index.failing = {"a"}
    budget = _budget()
    assert await _search(budget, "a") == [research_tools.SEARCH_FAILED]

    index.failing = set()

    assert "a1:" in (await _search(budget, "a"))[0]


async def test_a_model_that_asks_a_failed_search_again_has_it_run_again(index: _Index) -> None:
    """The tool loop's reminder points at a result above, and there is none (§14.4)."""
    index.failing = {"a"}
    asks = _completion(content="", tool_calls=(_call(SEARCH_TOOL_NAME, '{"query": "a"}'),))

    result = await run_tool_loop(
        _ScriptedTurn([asks, asks, _completion(content="done")]),  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_ROUND,
        effort="high",
        tools=ToolRunSet((build_search_tool(KNOWLEDGE, context=CONTEXT, budget=_budget()),)),
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    assert index.asked == ["a", "a"]
    answers = [message.content for message in result.messages if message.tool_call_id]
    assert answers == [research_tools.SEARCH_FAILED] * 2


async def test_a_search_whose_find_did_not_fit_may_be_asked_again(index: _Index) -> None:
    index.table = {"a": [_passage("a1")]}
    budget = _budget(characters=10, rounds=2)
    assert await _search(budget, "a") == [research_tools.ROUND_ROOM_USED]

    budget.round_characters = 20_000
    budget.begin_round(2, 1)

    assert "a1:" in (await _search(budget, "a"))[0]


def test_a_run_with_no_tool_calls_left_can_search_no_more() -> None:
    assert _wide(1, calls=0).exhausted


async def test_a_scholarly_task_never_reaches_the_general_web(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reached: list[Any] = []

    async def descend(registry: Any, *, eligible: Any, **_: Any) -> Grounding:
        reached.append(eligible)
        return Grounding(passages=())

    monkeypatch.setattr(retrieval, "descend", descend)
    for eligible in (None, research_tools.SCHOLARLY_SOURCES):
        await research_tools.run_searches(
            [{"query": f"mitosis {eligible}"}],
            knowledge=KNOWLEDGE,
            context=replace(CONTEXT, eligible=eligible),
            budget=_budget(),
        )

    assert reached == [None, research_tools.SCHOLARLY_SOURCES]
    allowed = sources.selected(reached[1], frozenset(SourceKind))
    assert SourceKind.WEB_SEARCH not in allowed
    assert {SourceKind.BOOK_LIBRARY, SourceKind.ACADEMIC} <= allowed
