"""Deep Research's search tool and its hidden budgets (§14.4), and the skill catalog's
two-stage disclosure (§15.3).

**The budgets are not on the tool's schema, by design** (§14.4): the model sees one
`query` parameter whatever the budget is, and a spent budget reaches it as the ordinary text
of a tool result. So what is pinned is that text, the order budgets are consumed in, and
that the passages a search found are collected for the report's bibliography — not parsed
back out of a rendered string.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from eulen.accounts import errors
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import research_tools, skills
from eulen.agent.models import Skill, SkillProvenance, SkillStatus
from eulen.agent.runtime import AgentRuntime
from eulen.inference.wire import WireRole
from eulen.knowledge import corpus
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.models import DocumentKind

PASSAGE = (
    "Mitosis is the process by which a eukaryotic cell separates the chromosomes in its "
    "nucleus into two identical sets in two nuclei."
)


def _context(
    runtime: AgentRuntime, embedded: list[str] | None = None
) -> research_tools.SearchContext:
    async def embed(text: str) -> Embedded:
        assert embedded is not None
        embedded.append(text)
        return Embedded(vectors=None, calls=())

    return research_tools.SearchContext(
        user_id=uuid.uuid4(),
        language="en",
        university_id=None,
        major_id=None,
        rung_ceiling=runtime.knowledge.rung_ceiling,
        descent_seconds=runtime.knowledge.descent_seconds,
        embed=embed if embedded is not None else None,
    )


def _budget(
    *, queries: int = 5, results: int = 20, characters: int = 10_000, rounds: int = 1
) -> research_tools.ResearchBudget:
    budget = research_tools.ResearchBudget(
        queries_remaining=queries,
        results_remaining=results,
        calls_remaining=20,
        round_characters=characters,
    )
    budget.begin_round(1, rounds)
    return budget


async def _seed(runtime: AgentRuntime) -> uuid.UUID:
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Introduction to Cell Biology",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        chunk = await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            page=41,
            bbox={"top": 0.1, "left": 0.1, "width": 0.5, "height": 0.05},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        return chunk.id


# ------------------------------------------------------------------------- the tool ---


def test_the_tool_offers_one_query_parameter_whatever_the_budget() -> None:
    parameters = research_tools.SEARCH_TOOL_DEFINITION.parameters
    assert list(parameters["properties"]) == ["query"]
    assert parameters["required"] == ["query"]


async def test_a_search_finds_a_passage_and_collects_it_for_the_bibliography(
    agent: AgentRuntime,
) -> None:
    chunk_id = await _seed(agent)
    embedded: list[str] = []
    budget = _budget()
    tool = research_tools.build_search_tool(
        agent.knowledge, context=_context(agent, embedded), budget=budget
    )

    result = await tool.run({"query": "  mitosis chromosomes  "})

    assert PASSAGE in result
    assert list(budget.gathered) == [chunk_id]
    assert budget.shown_in_round == {chunk_id: 1}
    assert embedded == ["mitosis chromosomes"]
    assert budget.queries_remaining == 4
    # Results are spent by what was shown, not by what was asked for.
    assert budget.results_remaining == 19
    assert budget.round_characters_remaining < 10_000


async def test_an_empty_query_costs_nothing(agent: AgentRuntime) -> None:
    budget = _budget()
    tool = research_tools.build_search_tool(agent.knowledge, context=_context(agent), budget=budget)

    assert await tool.run({"query": "   "}) == research_tools.EMPTY_QUERY_NOTICE
    assert await tool.run({}) == research_tools.EMPTY_QUERY_NOTICE
    assert budget.queries_remaining == 5


async def test_a_spent_query_budget_is_said_plainly(agent: AgentRuntime) -> None:
    tool = research_tools.build_search_tool(
        agent.knowledge, context=_context(agent), budget=_budget(queries=0)
    )

    assert await tool.run({"query": "mitosis"}) == research_tools.QUERY_BUDGET_EXHAUSTED


async def test_a_spent_result_budget_is_said_plainly_and_spends_no_query(
    agent: AgentRuntime,
) -> None:
    budget = _budget(results=0)
    tool = research_tools.build_search_tool(agent.knowledge, context=_context(agent), budget=budget)

    assert await tool.run({"query": "mitosis"}) == research_tools.RESULT_BUDGET_EXHAUSTED
    # The search was not run, so it was not charged against the run's queries.
    assert budget.queries_remaining == 5


async def test_a_passage_that_does_not_fit_the_round_is_not_cut_and_not_kept(
    agent: AgentRuntime,
) -> None:
    """The audit's F3: the third search of a typical run came back as an empty string, with
    no word of the character budget, while the passages it hid were added to the report's
    bibliography. A passage is shown whole or not at all, the query is told, and nothing the
    model did not read is collected."""
    await _seed(agent)
    budget = _budget(characters=40)
    tool = research_tools.build_search_tool(agent.knowledge, context=_context(agent), budget=budget)

    result = await tool.run({"query": "mitosis chromosomes"})

    assert result == research_tools.ROUND_ROOM_USED
    assert budget.gathered == {}
    assert budget.round_characters_remaining == 40


async def test_a_search_that_finds_nothing_says_so(agent: AgentRuntime) -> None:
    tool = research_tools.build_search_tool(
        agent.knowledge, context=_context(agent), budget=_budget()
    )

    result = await tool.run({"query": "quasicrystal phonon dispersion"})

    assert result
    assert PASSAGE not in result


async def test_a_second_search_for_what_was_already_shown_says_so(agent: AgentRuntime) -> None:
    await _seed(agent)
    budget = _budget()
    tool = research_tools.build_search_tool(agent.knowledge, context=_context(agent), budget=budget)
    await tool.run({"query": "mitosis chromosomes"})

    again = await tool.run({"query": "chromosomes nuclei"})

    assert again == research_tools.ALREADY_FOUND
    assert len(budget.gathered) == 1


# ---------------------------------------------------------------------- the catalog ---


def _skill(name: str, description: str) -> Skill:
    return Skill(
        owner_user_id=None,
        provenance=SkillProvenance.PLATFORM,
        name=name,
        description=description,
        body="b",
        status=SkillStatus.ACTIVE,
    )


def test_an_empty_catalog_costs_nothing() -> None:
    """No framing around no content (§15.3)."""
    assert skills.catalog_message((), description_limit=80) is None


def test_the_catalog_is_one_user_message_of_bounded_descriptions() -> None:
    entries = (_skill("Exam Cram", "x" * 500), _skill("Explain Simply", "Plain words."))

    message = skills.catalog_message(entries, description_limit=10)

    assert message is not None
    assert message.role is WireRole.USER
    assert message.content.splitlines() == [
        skills.CATALOG_OPEN,
        "- Exam Cram: " + "x" * 10,
        "- Explain Simply: Plain word",
        skills.CATALOG_CLOSE,
    ]


async def test_an_accepted_suggestion_becomes_an_agent_created_skill_on_mach_and_up(
    agent: AgentRuntime,
) -> None:
    """§15.1's middle rung: offered, never created silently, and the account's own once
    accepted. Idle cannot accept one."""
    candidate = skills.SuggestionCandidate(
        name="Three Questions", description="d" * 10_000, body="Ask me three questions."
    )
    user_id = uuid.uuid4()
    async with agent.database.session() as session:
        session.add(User(id=user_id, email=f"{user_id.hex}@example.edu.jo"))
        await session.flush()

        def on(tier: Tier) -> Subscription:
            return Subscription(user_id=user_id, tier=tier, status=SubscriptionStatus.ACTIVE)

        with pytest.raises(errors.ApiError) as refused:
            await skills.apply_suggestion(
                session,
                user_id=user_id,
                subscription=on(Tier.IDLE),
                candidate=candidate,
                settings=agent.settings,
            )
        assert refused.value.code is errors.ErrorCode.NOT_ENTITLED

        skill = await skills.apply_suggestion(
            session,
            user_id=user_id,
            subscription=on(Tier.MACH),
            candidate=candidate,
            settings=agent.settings,
        )

    assert skill.provenance is SkillProvenance.AGENT_CREATED
    assert skill.owner_user_id == user_id
    assert len(skill.description) == agent.settings.skill_description_max_characters
