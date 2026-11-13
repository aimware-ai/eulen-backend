"""Deep Research's two tools: search, over the same hierarchy Chat grounds against
(§12.1, §12.3, §14.4), and loading one of Eulen's skills into the run (§15.6).

## Model Experience

**Model-visible text:** each tool's `name`/`description`/`parameters` declaration
(costed and reviewed under `inference/tools.py`'s own block) — the skill tool's description
carries `services.skills.MENU` — and each call's result: for a search,
`eulen/knowledge/passages.py::block`'s numbered passage block, or one of the honest notices
below when a query is empty, redundant, refused for want of allowance, or found nothing; for a
skill, one of the four short notices `skill_notice` writes. Every notice says what happened and
what to do next; none is an empty string.

**Token effect:** proportional to how many searches a run actually makes, each one bounded by
the hidden budgets below — `deep_research_output_character_budget` per round, and the run's
query and result allowances shared fairly across its rounds — so the tool's own schema never
has to change to express a tighter one (§14.4). The skill tool's declaration is 266 tokens on
every research request, read from the provider's cache after the first, since the offered set
never changes within a run; a load answers in at most 22.

**KV cache effect:** none. The tool's own declaration is stable across a run's whole
tool-calling loop (`toolloop.py` never varies the offered set mid-run), but each
result is appended as a fresh `role: 'tool'` message and never replayed unchanged
across runs — a search result is per-invocation content, not a shared prefix.

---

**Reuses `retrieval.descend` verbatim rather than building a second retrieval path.**
Deep Research's "broader Elicit querying" (§12.1) was never a special Elicit-specific
tool, and the concept survives Elicit's removal (§10.8) unchanged — what makes Deep
Research *broader* is calling the `academic` rung's fan-out
(`eulen/knowledge/runtime.py::build_academic_providers`) many times across many batches
with different, model-chosen queries, rather than the one classification-gated call an ordinary turn
makes. Everything Phase 7/8 built — SSRF guarding, anti-bot detection, retraction
exclusion, the credibility stack, capability-state honesty — applies unchanged, and the
web rung still checks the student's own `web_search_enabled` toggle and still draws the
**separate** web-search quota exactly as it does inside an ordinary turn (§18.2): this
module invents no second meaning for that toggle or that pool.

## The budgets, and what each one means

Four hidden, non-model-facing budgets bound a run (§14.4), and each has one stated scope:

| Budget | Scope | Why |
|---|---|---|
| queries (`deep_research_query_budget`) | the run | what a run may spend on searching at all |
| results (`deep_research_search_result_budget`) | the run | how much evidence it may read |
| tool calls (`deep_research_tool_call_ceiling`) | the run | the backstop behind the repeat guard |
| characters (`deep_research_output_character_budget`) | **each round** | what a round adds |

**A run's queries and results are paced across its rounds** (`ResearchBudget.begin_round`):
a round may use at most its fair share of what remains, `ceil(remaining / rounds_left)`, so
the first round cannot spend the run's whole allowance and leave every later round to be told
"the budget is used up". An allowance a round did not use passes to the rounds after it.

**Results are merged round-robin, not first-come** (`_merge_round_robin`). The calls of one
model turn run together, and the evidence they return is dealt out one passage per query in
rank order until the round's room is spent, so a query that happens to be listed first cannot
take the whole of it. Calls that arrive one per turn are held to an equal share of what the
round has left among the queries it still allows — the same division, taken sequentially.

**Nothing is shown the model silently cut, and nothing is kept that it was not shown.** A
passage is shown whole or not at all; a query that gets none says why in plain words. The run's
bibliography (`gathered`) holds exactly the passages that appeared in a result, so the report
never cites evidence the research loop did not read. The old design truncated results from the
end — so the third search of a typical run came back empty, with no word of the character
budget — while still adding the hidden passages to the bibliography.
"""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from eulen.accounts.ledger import ModelCall
from eulen.agent.runs import LeaseLostError
from eulen.agent.stopcondition import Evidence
from eulen.agent.toolloop import StopRequestedError, ToolExecution
from eulen.inference.metered import HoldExhaustedError
from eulen.inference.tools import ToolDefinition
from eulen.knowledge import passages, retrieval
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.passages import Passage
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.sources import SourceRequest
from eulen.knowledge.text import query_language
from eulen.services import skills as skill_library

logger = logging.getLogger(__name__)

SEARCH_TOOL_NAME: Final = "search"

SEARCH_TOOL_DEFINITION: Final = ToolDefinition(
    name=SEARCH_TOOL_NAME,
    description=(
        "Search course material, the student's own uploads, and academic and web "
        "sources for information relevant to the research task. Call this as many "
        "times as you need with different, specific queries. Returns the passages "
        "found, each labelled with what kind of source it came from."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "A specific, focused search query — not the whole "
                "research question restated, but one aspect of it.",
            }
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)

SEARCH_TIMEOUT_MARGIN_SECONDS: Final = 10.0
"""What one search call may spend beyond its own descent deadline (§14.4).

The tool declares its own cooperative timeout rather than taking the loop's uniform
default: a search embeds its query and then walks the hierarchy under
`SearchContext.descent_seconds`, so the wall-clock bound that fits it is that deadline
plus a margin for the embed — not a number chosen for a tool that does something else.
The margin is deliberately generous, because the descent's own deadline is what a slow
rung is stopped by; this outer bound only catches a call that has stopped making progress
altogether."""

RESULTS_PER_QUERY: Final = 6
"""How many passages one search call asks the hierarchy for.

Deliberately smaller than a chat turn's own `retrieval_top_k`: Deep Research calls this
many times over a run, and a narrower per-call ask is what makes the round-robin merge
across queries meaningful rather than one call exhausting the whole result budget."""

EmbedFn = Callable[[str], Awaitable[Embedded]]
"""How a search query becomes a vector, and what that cost (`chat.runtime.build_embedder`)."""


QUERY_BUDGET_EXHAUSTED: Final = (
    "The search budget for this task has been used up. Write your answer from what "
    "you have already found."
)
RESULT_BUDGET_EXHAUSTED: Final = (
    "The result budget for this task is exhausted, so this search was not run. Write "
    "your answer from what you have already found."
)
ROUND_ALLOWANCE_USED: Final = (
    "This round's search allowance is used up, so this search was not run. Stop searching "
    "for now and briefly note what you found and what still feels thin."
)
ROUND_ROOM_USED: Final = (
    "This round's room for evidence is used up, so what this search found is not shown. "
    "Stop searching for now and briefly note what you found and what still feels thin."
)
ALREADY_FOUND: Final = (
    "Everything this search found is already in the results above. Try a different angle."
)
SEARCH_FAILED: Final = (
    "This search could not be completed. Treat it as though it found nothing, and try a "
    "narrower query if you need this information."
)
NOTHING_FOUND: Final = "Nothing was found for this query."
EMPTY_QUERY_NOTICE: Final = "A search query cannot be empty."


def _overhead() -> int:
    """The characters `passages.block` adds around its passages — the grounding delimiters and
    the two fixed instructions — which every non-empty result carries and the round's room pays
    for, measured from the renderer rather than written down."""
    sample = Passage(
        chunk_id=uuid.UUID(int=0),
        document_id=uuid.UUID(int=0),
        document_title="",
        text="",
        disclosure="",
        score=0.0,
    )
    return len(passages.block([sample]) or "") - len(passages.render([sample]))


BLOCK_OVERHEAD: Final = _overhead()


def passage_cost(passage: Passage) -> int:
    """What showing `passage` costs the round's room, in characters."""
    return len(passages.render([passage])) + 2  # the blank line between passages


def evidence_of(shown: tuple[Passage, ...]) -> tuple[Evidence, ...]:
    """The stop statistic's input from passages the model was shown: their own words, keyed by
    the document they came from, and nothing the tool wrapped around them (`stopcondition`)."""
    return tuple(
        Evidence(source=str(passage.document_id), text=f"{passage.document_title}\n{passage.text}")
        for passage in shown
    )


@dataclass(slots=True)
class ResearchBudget:
    """§14.4's hidden, non-model-facing budgets, shared across one Deep Research run.

    Never exposed on the tool's schema — see this module's docstring. Its state is plain
    counters and the gathered passages, so a run checkpointed at a round boundary
    (`eulen/agent/checkpoint.py`) is restored to exactly the allowances it had left.

    **Also the run's passage collector.** The tool loop only ever sees rendered text —
    that is all a model-facing tool result can be — so the structured `Passage`
    objects a search actually found have nowhere else to live for the synthesis pass
    to build the run's final, deduplicated bibliography from (§10.12). Collected here
    rather than parsed back out of a rendered string, which would be lossy and fragile
    for something citation verification depends on being exact. Only passages the model
    was *shown* are collected.
    """

    queries_remaining: int
    results_remaining: int
    calls_remaining: int
    round_characters: int
    """What one round's results may add to the context, in characters (per round)."""

    gathered: dict[uuid.UUID, Passage] = field(default_factory=dict)
    """Every distinct passage shown this run, keyed by chunk id, in the order first shown."""

    shown_in_round: dict[uuid.UUID, int] = field(default_factory=dict)
    """Which round each gathered passage was first shown in (1-based)."""

    round_number: int = 0
    round_queries_remaining: int = 0
    round_results_remaining: int = 0
    round_characters_remaining: int = 0
    searches_this_round: int = 0
    """How many searches this round actually ran — what tells a batch that searched and found
    nothing new from one that was never able to search."""

    def begin_round(self, round_number: int, rounds_left: int) -> None:
        """Open a round with its fair share of what the run has left (see the module docs)."""
        left = max(1, rounds_left)
        self.round_number = round_number
        self.round_queries_remaining = min(
            self.queries_remaining, math.ceil(self.queries_remaining / left)
        )
        self.round_results_remaining = min(
            self.results_remaining, math.ceil(self.results_remaining / left)
        )
        self.round_characters_remaining = self.round_characters
        self.searches_this_round = 0

    @property
    def exhausted(self) -> bool:
        """Whether the run can search no more: its queries or its results are spent."""
        return self.queries_remaining <= 0 or self.results_remaining <= 0

    def round_evidence(self) -> tuple[Passage, ...]:
        """The passages first shown this round, in order."""
        return tuple(
            passage
            for chunk_id, passage in self.gathered.items()
            if self.shown_in_round.get(chunk_id) == self.round_number
        )


@dataclass(frozen=True, slots=True)
class SearchContext:
    """What one Deep Research run's search tool needs to know about the student
    asking, held once and reused across every call in the run."""

    user_id: uuid.UUID
    language: str
    university_id: uuid.UUID | None
    major_id: uuid.UUID | None
    rung_ceiling: int
    descent_seconds: float
    embed: EmbedFn | None = None
    shared: bool = False
    """Whether the run reports into a thread shared through a study group (§16.5), so its
    searches leave the student's own uploads unread (`SourceRequest.shared`)."""

    reservation_id: uuid.UUID | None = None
    """The run's hold, which every rung a search reaches charges what it spent to (§18.6)."""

    record: Callable[[ModelCall], None] | None = None
    """Where a search's query embedding is charged — the run's own `Turn` (§18.9)."""


def _merge_round_robin(
    ranked: list[tuple[Passage, ...]],
    *,
    taken: set[uuid.UUID],
    share_results: int,
    share_characters: int,
    round_results: int,
    round_characters: int,
) -> list[list[Passage]]:
    """Deal the round's evidence out one passage per query, in rank order (§14.4).

    `ranked[j]` is query `j`'s results best-first. Each pass over the queries gives every one
    that still has something to show its next passage the room to take it, until the room
    runs out. A passage already `taken` — shown earlier this run, or already dealt to another
    query this round — is skipped, so one passage is never shown twice. A query whose next
    passage does not fit is finished: rank order is kept, and a smaller, lower-ranked passage
    is never shown in its place.

    Two rooms bound every passage. The **share** is what these queries are entitled to of the
    round (their fraction of the queries it allows); the **round** is everything it has left.
    A query's *first* passage is tested against the round alone, so a share smaller than one
    passage can never be the reason a query shows nothing while the round still has room.
    """
    chosen: list[list[Passage]] = [[] for _ in ranked]
    cursor = [0] * len(ranked)
    active = list(range(len(ranked)))
    share_left, share_room = share_results, share_characters
    round_left, round_room = round_results, round_characters
    while active and round_left > 0:
        for index in list(active):
            candidate: Passage | None = None
            while cursor[index] < len(ranked[index]):
                option = ranked[index][cursor[index]]
                cursor[index] += 1
                if option.chunk_id not in taken:
                    candidate = option
                    break
            if candidate is None:
                active.remove(index)
                continue
            first = not chosen[index]
            cost = passage_cost(candidate) + (BLOCK_OVERHEAD if first else 0)
            room = round_room if first else min(share_room, round_room)
            count = round_left if first else min(share_left, round_left)
            if cost > room or count <= 0:
                active.remove(index)
                continue
            chosen[index].append(candidate)
            taken.add(candidate.chunk_id)
            share_room, round_room = share_room - cost, round_room - cost
            share_left, round_left = share_left - 1, round_left - 1
            if round_left <= 0:
                break
    return chosen


async def _search_one(
    query: str,
    *,
    knowledge: KnowledgeRuntime,
    context: SearchContext,
) -> retrieval.Grounding | None:
    embedding: tuple[float, ...] | None = None
    if context.embed is not None:
        embedded = await context.embed(query)
        if context.record is not None:
            for call in embedded.calls:
                context.record(call)
        vector = embedded.vectors[0] if embedded.vectors else None
        embedding = tuple(vector) if vector is not None else None

    request = SourceRequest(
        query=query,
        language=query_language(query, fallback=context.language),
        embedding=embedding,
        wanted=RESULTS_PER_QUERY,
        deadline_seconds=context.descent_seconds,
        university_id=context.university_id,
        major_id=context.major_id,
        user_id=context.user_id,
        reservation_id=context.reservation_id,
        shared=context.shared,
        background=True,
    )
    return await retrieval.descend(
        knowledge.registry,
        request=request,
        budget=knowledge.budget(),
        eligible=None,
        top_k=RESULTS_PER_QUERY,
    )


async def run_searches(
    calls: list[dict[str, Any]],
    *,
    knowledge: KnowledgeRuntime,
    context: SearchContext,
    budget: ResearchBudget,
) -> list[str]:
    """Run the searches of one model turn together, and answer each in order.

    Admission is decided call by call, in order, against the run's and the round's allowances;
    the searches admitted run concurrently; their evidence is merged round-robin under the
    share of the round's room those calls are entitled to (see the module docs). Every call is
    answered with text — a refusal and a failure included — so the model never reads an empty
    result and never has to guess what happened.
    """
    answers: list[str | None] = [None] * len(calls)
    admitted: list[tuple[int, str]] = []
    queries_before_admission = budget.round_queries_remaining
    for index, args in enumerate(calls):
        query = str(args.get("query", "")).strip()
        if not query:
            answers[index] = EMPTY_QUERY_NOTICE
        elif budget.queries_remaining <= 0:
            answers[index] = QUERY_BUDGET_EXHAUSTED
        elif budget.results_remaining <= 0:
            answers[index] = RESULT_BUDGET_EXHAUSTED
        elif budget.round_queries_remaining <= 0 or budget.round_results_remaining <= 0:
            answers[index] = ROUND_ALLOWANCE_USED
        else:
            budget.queries_remaining -= 1
            budget.round_queries_remaining -= 1
            budget.searches_this_round += 1
            admitted.append((index, query))
    if not admitted:
        return [answer or "" for answer in answers]

    outcomes = await asyncio.gather(
        *(_search_one(query, knowledge=knowledge, context=context) for _, query in admitted),
        return_exceptions=True,
    )
    for outcome in outcomes:
        if isinstance(outcome, (StopRequestedError, LeaseLostError, HoldExhaustedError)):
            raise outcome
        if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
            raise outcome

    # The share of the round these calls are entitled to: their fraction of the queries the
    # round still allowed when they were admitted, rounded up so a lone final call gets all
    # that is left.
    entitled = len(admitted) / max(1, queries_before_admission)
    round_results = min(budget.round_results_remaining, budget.results_remaining)
    groundings = [None if isinstance(item, BaseException) else item for item in outcomes]
    chosen = _merge_round_robin(
        [grounding.passages if grounding is not None else () for grounding in groundings],
        taken=set(budget.gathered),
        share_results=max(1, math.ceil(round_results * entitled)),
        share_characters=int(budget.round_characters_remaining * entitled),
        round_results=round_results,
        round_characters=budget.round_characters_remaining,
    )

    for position, (index, _query) in enumerate(admitted):
        outcome = outcomes[position]
        grounding = groundings[position]
        selected = chosen[position]
        if isinstance(outcome, BaseException):
            answers[index] = SEARCH_FAILED
        elif selected:
            used = BLOCK_OVERHEAD + sum(passage_cost(passage) for passage in selected)
            budget.round_characters_remaining = max(0, budget.round_characters_remaining - used)
            budget.round_results_remaining = max(0, budget.round_results_remaining - len(selected))
            budget.results_remaining = max(0, budget.results_remaining - len(selected))
            for passage in selected:
                budget.gathered.setdefault(passage.chunk_id, passage)
                budget.shown_in_round.setdefault(passage.chunk_id, budget.round_number)
            answers[index] = passages.block(selected, grounding.states() if grounding else ())
        elif grounding is not None and grounding.passages:
            answers[index] = (
                ALREADY_FOUND
                if all(item.chunk_id in budget.gathered for item in grounding.passages)
                else ROUND_ROOM_USED
            )
        else:
            answers[index] = (
                passages.block([], grounding.states()) if grounding is not None else None
            ) or NOTHING_FOUND
    return [answer or "" for answer in answers]


def build_search_tool(
    knowledge: KnowledgeRuntime, *, context: SearchContext, budget: ResearchBudget
) -> ToolExecution:
    """One Deep Research run's search tool, closed over its own budget and context.

    A fresh `ToolExecution` per run rather than a shared one, because `budget` is
    mutable, per-run state (§14.4) — sharing it across concurrent runs would let one
    student's research exhaust a budget meant for another's.
    """

    async def run(args: dict[str, Any]) -> str:
        [answer] = await run_searches([args], knowledge=knowledge, context=context, budget=budget)
        return answer

    async def run_group(calls: list[dict[str, Any]]) -> list[str]:
        return await run_searches(calls, knowledge=knowledge, context=context, budget=budget)

    return ToolExecution(
        definition=SEARCH_TOOL_DEFINITION,
        run=run,
        timeout_seconds=context.descent_seconds + SEARCH_TIMEOUT_MARGIN_SECONDS,
        counts_toward_repeat_guard=True,
        run_group=run_group,
    )


# ------------------------------------------------------------------- the skill tool ---

LOAD_SKILL_TOOL_NAME: Final = "load_skill"

LOAD_SKILL_TOOL_DEFINITION: Final = ToolDefinition(
    name=LOAD_SKILL_TOOL_NAME,
    description=(
        "Apply one of Eulen's skills to the report you will write — for example a citation style "
        "the student asked for. Load a skill only when the student's request calls for it, never "
        "on a guess. One skill per category can be active, and one already active stays.\n\n"
        + skill_library.MENU
    ),
    parameters={
        "type": "object",
        "properties": {
            "skill": {
                "type": "string",
                "enum": [skill.id for skill in skill_library.LIBRARY],
                "description": "The skill's identifier.",
            }
        },
        "required": ["skill"],
        "additionalProperties": False,
    },
)
"""Loading a skill while research is under way (§15.6, founder decision 2026-11-12).

**Offered on every round, whatever is active**, so the tool set a run offers is the same with
every skill active or none (§15.2, §32.50) and the declaration sits in the cached prefix. A skill
grants the run nothing through it: loading one records which instructions the report follows,
and the searches go on exactly as before."""


def skill_notice(outcome: skill_library.LoadOutcome) -> str:
    """What a load answers, in a sentence the model can act on."""
    if outcome.status is skill_library.LoadStatus.LOADED and outcome.skill is not None:
        return f"{outcome.skill.name.en} is now active: the report will follow it."
    if outcome.status is skill_library.LoadStatus.ALREADY_ACTIVE and outcome.skill is not None:
        return f"{outcome.skill.name.en} is already active."
    if outcome.status is skill_library.LoadStatus.CATEGORY_TAKEN and outcome.occupant is not None:
        return (
            f"{outcome.occupant.name.en} is already active for this category and stays; only one "
            "skill of a category can be active."
        )
    return "No skill has that identifier."


class ActiveSkills(Protocol):
    """Where a run keeps the skills its report follows: `checkpoint.RunCheckpoint`.

    A protocol rather than the class, because `checkpoint` imports this module."""

    skills: list[str]


def build_skill_tool(state: ActiveSkills) -> ToolExecution:
    """One run's skill tool, over the run's own active skills (`RunCheckpoint.skills`).

    **It reads and replaces `state.skills` on every load, and never keeps the list.** The run
    replaces that list itself when the plan's picks are merged (`DeepResearch._plan_run`) after
    the tool is built, so a tool that kept the list it was given loaded into one nothing read
    and the report never followed the skill. Through the checkpoint, a loaded skill is saved
    with the round that loaded it and the report reads it from the same place it reads every
    other. The one-per-category rule is `services.skills.load`'s, the same rule a chat turn and
    a request are held to. Bookkeeping, so a repeated load is answered rather than treated as a
    loop.
    """

    async def run(args: dict[str, Any]) -> str:
        outcome = skill_library.load(skill_library.recall(state.skills), str(args.get("skill", "")))
        if outcome.status is skill_library.LoadStatus.LOADED:
            state.skills = skill_library.identifiers(outcome.active)
        logger.info("A research run asked for a skill", extra={"skill_load": outcome.status.value})
        return skill_notice(outcome)

    return ToolExecution(
        definition=LOAD_SKILL_TOOL_DEFINITION, run=run, counts_toward_repeat_guard=False
    )


__all__ = [
    "ALREADY_FOUND",
    "BLOCK_OVERHEAD",
    "EMPTY_QUERY_NOTICE",
    "LOAD_SKILL_TOOL_DEFINITION",
    "LOAD_SKILL_TOOL_NAME",
    "NOTHING_FOUND",
    "QUERY_BUDGET_EXHAUSTED",
    "RESULTS_PER_QUERY",
    "RESULT_BUDGET_EXHAUSTED",
    "ROUND_ALLOWANCE_USED",
    "ROUND_ROOM_USED",
    "SEARCH_FAILED",
    "SEARCH_TIMEOUT_MARGIN_SECONDS",
    "SEARCH_TOOL_DEFINITION",
    "SEARCH_TOOL_NAME",
    "ActiveSkills",
    "EmbedFn",
    "ResearchBudget",
    "SearchContext",
    "build_search_tool",
    "build_skill_tool",
    "evidence_of",
    "passage_cost",
    "run_searches",
    "skill_notice",
]
