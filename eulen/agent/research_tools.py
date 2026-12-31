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
web rung still checks whether web search is on for the student (`accounts.web_search`) and still
draws the **separate** web-search quota exactly as it does inside an ordinary turn (§18.2): this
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
"the budget is used up". An allowance a round did not use passes to the rounds after it. A round
of several tasks may take more than that share — `QUERIES_PER_TASK` each — but never more than
half of what the run has left, so a wide start always leaves something to follow it up with.

**A round's tasks each get their own part of it** (`ResearchBudget.split`, `absorb`). Tasks run
at once and none sees another's results, so each has its own queries, results, tool calls and
room, and the round's totals are the sum: splitting a round never lets it read more. Together
they may add no more characters to a run than `deep_research_batch_ceiling` rounds of one task
would, which is what the report's room under the cost ceiling is sized for.

**No search is paid for twice in a run** (`ResearchBudget.asked`). Every search is recorded with
the passages it showed. A task that asks for one an earlier task ran is shown those passages
again without another search, and is told when the search found nothing or is running now. A
passage an earlier round showed is shown to a later task only when its search found nothing new,
because the task that read it first has reported what it says.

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
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Protocol

from eulen.accounts.ledger import ModelCall
from eulen.agent.runs import LeaseLostError
from eulen.agent.stopcondition import Evidence
from eulen.agent.toolloop import StopRequestedError, ToolExecution
from eulen.inference.tools import ToolDefinition
from eulen.knowledge import passages, retrieval
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.passages import Passage
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.sources import SourceKind, SourceRequest
from eulen.knowledge.text import query_language
from eulen.services import skills as skill_library

logger = logging.getLogger(__name__)

SEARCH_TOOL_NAME: Final = "search"

SEARCH_TOOL_DEFINITION: Final = ToolDefinition(
    name=SEARCH_TOOL_NAME,
    description=(
        "Search course material, the person's own uploads, and academic and web "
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

QUERIES_PER_TASK: Final = 2
"""What a task sharing a round is given where the run can afford it: one search to see what there
is, and one to follow up what it showed."""

SCHOLARLY_SOURCES: Final = (SourceKind.ACADEMIC, SourceKind.PAPER_PASSAGES)
"""What a task that may not rest on a general web page searches. The library and the student's
own material are always consulted as well (`sources.ALWAYS_CONSULTED`)."""

EmbedFn = Callable[[str], Awaitable[Embedded]]
"""How a search query becomes a vector, and what that cost (`chat.runtime.build_embedder`)."""

WithdrawnFn = Callable[[Collection[uuid.UUID]], Awaitable[Collection[uuid.UUID]]]
"""Which of these documents may not be used, because their papers are retracted. It never raises."""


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
ALREADY_SEARCHED: Final = (
    "This search has already been run for this research, and it has nothing more to show. Try a "
    "different query."
)
NOTHING_FOUND: Final = "Nothing was found for this query."
EMPTY_QUERY_NOTICE: Final = "A search query cannot be empty."


def _overhead(*, retracted: bool = False) -> int:
    """The characters `passages.block` adds around its passages — the grounding delimiters and
    the fixed instructions — which the round's room pays for on every non-empty result, measured
    from the renderer rather than written down. More with a passage of a `retracted` paper."""
    sample = Passage(
        chunk_id=uuid.UUID(int=0),
        document_id=uuid.UUID(int=0),
        document_title="",
        text="",
        disclosure="",
        score=0.0,
        retracted=retracted,
    )
    return len(passages.block([sample], evidence_only=True) or "") - len(passages.render([sample]))


BLOCK_OVERHEAD: Final = _overhead()

_RETRACTED_OVERHEAD: Final = _overhead(retracted=True) - BLOCK_OVERHEAD
"""What a block asks beside its first passage of a retracted paper (`RETRACTED_INSTRUCTION`)."""


def passage_cost(passage: Passage) -> int:
    """What showing `passage` costs the round's room, in characters."""
    asked = _RETRACTED_OVERHEAD if passage.retracted else 0
    return len(passages.render([passage])) + 2 + asked  # the blank line between passages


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

    asked: dict[str, tuple[uuid.UUID, ...] | None] = field(default_factory=dict)
    """Every search this run has made, by `search_key`, with the passages it showed — none, where
    it found nothing. `None` while it is running, and for one made before this was recorded.
    Shared by a round's tasks as it fills."""

    known: Mapping[uuid.UUID, Passage] = field(default_factory=dict)
    """What earlier rounds showed, for a task that has not itself seen it."""

    def begin_round(self, round_number: int, rounds_left: int, *, tasks: int = 1) -> None:
        """Open a round with its fair share of what the run has left (see the module docs)."""
        left = max(1, rounds_left)
        queries = math.ceil(self.queries_remaining / left)
        results = math.ceil(self.results_remaining / left)
        if tasks > 1 and self.queries_remaining > 0:
            wide = min(tasks * QUERIES_PER_TASK, math.ceil(self.queries_remaining / 2))
            if wide > queries:
                # The results that go with them: the same fraction of what is left.
                results = math.ceil(self.results_remaining * wide / self.queries_remaining)
                queries = wide
        self.round_number = round_number
        self.round_queries_remaining = min(self.queries_remaining, queries)
        self.round_results_remaining = min(self.results_remaining, results)
        self.round_characters_remaining = self.round_characters
        self.searches_this_round = 0

    def split(self, tasks: int, *, rounds: int) -> list[ResearchBudget]:
        """This round's allowances, divided between the tasks that will run it at once.

        Each task reads its results into a context of its own, so each gets a whole round's
        characters, up to what `rounds` rounds of one task could have added to the run."""
        spent = sum(passage_cost(passage) for passage in self.gathered.values())
        room = max(0, self.round_characters * rounds - spent) // tasks
        calls = max(1, self.calls_remaining // tasks) if self.calls_remaining > 0 else 0
        queries = _divided(self.round_queries_remaining, tasks)
        results = _divided(self.round_results_remaining, tasks)
        return [
            ResearchBudget(
                queries_remaining=self.queries_remaining,
                results_remaining=self.results_remaining,
                calls_remaining=calls,
                round_characters=self.round_characters,
                round_number=self.round_number,
                round_queries_remaining=queries[index],
                round_results_remaining=results[index],
                round_characters_remaining=(
                    self.round_characters_remaining
                    if tasks == 1
                    else min(self.round_characters, room)
                ),
                asked=self.asked,
                known=self.gathered,
            )
            for index in range(tasks)
        ]

    def absorb(self, shares: Sequence[ResearchBudget]) -> None:
        """Take back what a round's tasks used and found. A passage two of them were shown is
        one passage of the run's, and spends one result."""
        for share in shares:
            self.queries_remaining = max(0, self.queries_remaining - share.searches_this_round)
            self.searches_this_round += share.searches_this_round
            for chunk_id, passage in share.gathered.items():
                if chunk_id not in self.gathered:
                    self.gathered[chunk_id] = passage
                    self.shown_in_round[chunk_id] = self.round_number
                    self.results_remaining = max(0, self.results_remaining - 1)

    def leave_out(self, documents: Collection[uuid.UUID]) -> set[uuid.UUID]:
        """Take these documents' passages out of what the run gathered, and say which they were.
        The searches and results they were found with stay spent."""
        gone = {c for c, passage in self.gathered.items() if passage.document_id in documents}
        for chunk_id in gone:
            del self.gathered[chunk_id]
            self.shown_in_round.pop(chunk_id, None)
        return gone

    @property
    def exhausted(self) -> bool:
        """Whether the run can search no more: its queries, results or tool calls are spent."""
        return (
            self.queries_remaining <= 0 or self.results_remaining <= 0 or self.calls_remaining <= 0
        )

    def round_evidence(self) -> tuple[Passage, ...]:
        """The passages first shown this round, in order."""
        return tuple(
            passage
            for chunk_id, passage in self.gathered.items()
            if self.shown_in_round.get(chunk_id) == self.round_number
        )


def _divided(amount: int, parts: int) -> list[int]:
    """`amount` in `parts` whole shares as even as they can be, the larger ones first."""
    each, over = divmod(amount, parts)
    return [each + (index < over) for index in range(parts)]


def search_key(query: str) -> str:
    """A search's identity across a run: case and spacing aside, as the repeat guard's is."""
    return " ".join(query.split()).casefold()


@dataclass(frozen=True, slots=True)
class SearchContext:
    """What one Deep Research run's search tool needs to know about the student
    asking, held once and reused across every call in the run."""

    user_id: uuid.UUID
    thread_id: uuid.UUID | None
    typed: str
    """The run's question as the student wrote it: the model writes every search made for it
    (`SourceRequest.typed`)."""

    language: str
    university_id: uuid.UUID | None
    major_id: uuid.UUID | None
    descent_seconds: float
    embed: EmbedFn | None = None
    shared: bool = False
    """Whether the run reports into a thread shared through a study group (§16.5), so its
    searches leave the student's own uploads unread (`SourceRequest.shared`)."""

    reservation_id: uuid.UUID | None = None
    """The run's action, which every rung a search reaches charges what it spent to (§18.6)."""

    record: Callable[[ModelCall], None] | None = None
    """Where a search's query embedding is charged — the run's own `Turn` (§18.9)."""

    eligible: tuple[SourceKind, ...] | None = None
    """Which kinds of source the searches may reach, or `None` for every one (§10.2)."""

    withdrawn: WithdrawnFn | None = None
    """Which of the papers a search found are known by now to be retracted (§32.164)."""


class SearchObserver(Protocol):
    """Who is told, as a task searches, what it searched for and which passages it read: the
    run's activity trail (`trail.TaskTrail`). Told only of searches actually made and of
    passages actually shown, the same passages the run's bibliography keeps."""

    async def searching(self, queries: Sequence[str]) -> None: ...

    async def read(self, passages: Sequence[Passage]) -> None: ...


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
        thread_id=context.thread_id,
        typed=context.typed,
        reservation_id=context.reservation_id,
        shared=context.shared,
        background=True,
    )
    return await retrieval.descend(
        knowledge.registry,
        request=request,
        budget=knowledge.budget(),
        eligible=context.eligible,
        top_k=RESULTS_PER_QUERY,
    )


async def run_searches(
    calls: list[dict[str, Any]],
    *,
    knowledge: KnowledgeRuntime,
    context: SearchContext,
    budget: ResearchBudget,
    observer: SearchObserver | None = None,
) -> list[str]:
    """Run the searches of one model turn together, and answer each in order.

    Admission is decided call by call, in order, against the run's and the round's allowances;
    the searches admitted run concurrently; their evidence is merged round-robin under the
    share of the round's room those calls are entitled to (see the module docs). Every call is
    answered with text — a refusal and a failure included — so the model never reads an empty
    result and never has to guess what happened.

    `observer` is told of each admitted search before it runs and of the passages shown once
    they are chosen; a refused or repeated search is not a search, and is not reported.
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
        elif search_key(query) in budget.asked:
            answers[index] = _shown_again(
                _known(budget, budget.asked[search_key(query)] or ()), budget, ALREADY_SEARCHED
            )
        elif budget.round_queries_remaining <= 0 or budget.round_results_remaining <= 0:
            answers[index] = ROUND_ALLOWANCE_USED
        else:
            budget.asked[search_key(query)] = None
            budget.queries_remaining -= 1
            budget.round_queries_remaining -= 1
            budget.searches_this_round += 1
            admitted.append((index, query))
    if not admitted:
        return [answer or "" for answer in answers]

    try:
        if observer is not None:
            await observer.searching([query for _, query in admitted])
        outcomes = await asyncio.gather(
            *(_search_one(query, knowledge=knowledge, context=context) for _, query in admitted),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, (StopRequestedError, LeaseLostError)):
                raise outcome
            if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
                raise outcome
        groundings = await _without_withdrawn(
            [None if isinstance(item, BaseException) else item for item in outcomes], context
        )
    except BaseException:
        # Ended before it answered: what was not found out may be asked again.
        for _, query in admitted:
            budget.asked.pop(search_key(query), None)
        raise

    # The share of the round these calls are entitled to: their fraction of the queries the
    # round still allowed when they were admitted, rounded up so a lone final call gets all
    # that is left.
    entitled = len(admitted) / max(1, queries_before_admission)
    round_results = min(budget.round_results_remaining, budget.results_remaining)
    chosen = _merge_round_robin(
        [grounding.passages if grounding is not None else () for grounding in groundings],
        taken=set(budget.gathered) | set(budget.known),
        share_results=max(1, math.ceil(round_results * entitled)),
        share_characters=int(budget.round_characters_remaining * entitled),
        round_results=round_results,
        round_characters=budget.round_characters_remaining,
    )

    shown: list[Passage] = []
    for position, (index, query) in enumerate(admitted):
        outcome = outcomes[position]
        grounding = groundings[position]
        selected = chosen[position]
        key = search_key(query)
        if isinstance(outcome, BaseException):
            budget.asked.pop(key, None)
            answers[index] = SEARCH_FAILED
        elif selected:
            used = BLOCK_OVERHEAD + sum(passage_cost(passage) for passage in selected)
            budget.round_characters_remaining = max(0, budget.round_characters_remaining - used)
            budget.round_results_remaining = max(0, budget.round_results_remaining - len(selected))
            budget.results_remaining = max(0, budget.results_remaining - len(selected))
            for passage in selected:
                budget.gathered.setdefault(passage.chunk_id, passage)
                budget.shown_in_round.setdefault(passage.chunk_id, budget.round_number)
            budget.asked[key] = tuple(passage.chunk_id for passage in selected)
            shown.extend(selected)
            answers[index] = passages.block(
                selected, grounding.states() if grounding else (), evidence_only=True
            )
        elif grounding is not None and grounding.passages:
            found = tuple(item.chunk_id for item in grounding.passages)
            if all(item in budget.gathered or item in budget.known for item in found):
                budget.asked[key] = found
                answers[index] = _shown_again(_known(budget, found), budget, ALREADY_FOUND)
            else:
                budget.asked.pop(key, None)
                answers[index] = ROUND_ROOM_USED
        else:
            budget.asked[key] = ()
            answers[index] = (
                passages.block([], grounding.states(), evidence_only=True)
                if grounding is not None
                else None
            ) or NOTHING_FOUND
    if observer is not None and shown:
        await observer.read(shown)
    return [answer or "" for answer in answers]


async def _without_withdrawn(
    groundings: Sequence[retrieval.Grounding | None], context: SearchContext
) -> list[retrieval.Grounding | None]:
    """What each search found, without the papers another has learnt are retracted meanwhile.

    A search leaves out what it knows of by itself (`retrieval.descend`), and one beside it, in this
    turn or in another task, can learn more before it ends."""
    if context.withdrawn is None:
        return list(groundings)
    found = {p.document_id for each in groundings if each is not None for p in each.passages}
    gone = await context.withdrawn(found)
    return [
        each
        if each is None
        else replace(each, passages=tuple(p for p in each.passages if p.document_id not in gone))
        for each in groundings
    ]


def _known(budget: ResearchBudget, found: Sequence[uuid.UUID]) -> list[Passage]:
    """The passages among `found` that an earlier round showed and this task has not seen."""
    return [
        budget.known[chunk_id]
        for chunk_id in found
        if chunk_id in budget.known and chunk_id not in budget.gathered
    ]


def _shown_again(earlier: Sequence[Passage], budget: ResearchBudget, otherwise: str) -> str:
    """Passages an earlier round found, for a task whose context never held them: shown in rank
    order while there is room, or `otherwise` when there are none.

    They spend the task's room and none of the run's results, which count evidence, not reading.
    """
    selected: list[Passage] = []
    room = budget.round_characters_remaining - BLOCK_OVERHEAD
    for passage in earlier:
        if passage_cost(passage) > room:
            break
        room -= passage_cost(passage)
        selected.append(passage)
    if not selected:
        return ROUND_ROOM_USED if earlier else otherwise
    budget.round_characters_remaining = room
    for passage in selected:
        budget.gathered[passage.chunk_id] = passage
    return passages.block(selected, evidence_only=True) or otherwise


def build_search_tool(
    knowledge: KnowledgeRuntime,
    *,
    context: SearchContext,
    budget: ResearchBudget,
    observer: SearchObserver | None = None,
) -> ToolExecution:
    """One Deep Research task's search tool, closed over its own budget and context.

    A fresh `ToolExecution` per task rather than a shared one, because `budget` is
    mutable state (§14.4) — sharing it would let one task, or one student's run, exhaust a
    budget meant for another's. `observer` is the task's part of the run's trail.
    """

    async def run(args: dict[str, Any]) -> str:
        [answer] = await run_searches(
            [args], knowledge=knowledge, context=context, budget=budget, observer=observer
        )
        return answer

    async def run_group(calls: list[dict[str, Any]]) -> list[str]:
        return await run_searches(
            calls, knowledge=knowledge, context=context, budget=budget, observer=observer
        )

    return ToolExecution(
        definition=SEARCH_TOOL_DEFINITION,
        run=run,
        timeout_seconds=context.descent_seconds + SEARCH_TIMEOUT_MARGIN_SECONDS,
        counts_toward_repeat_guard=True,
        run_group=run_group,
        failures=frozenset({SEARCH_FAILED}),
    )


# ------------------------------------------------------------------- the skill tool ---

LOAD_SKILL_TOOL_NAME: Final = "load_skill"

LOAD_SKILL_TOOL_DEFINITION: Final = ToolDefinition(
    name=LOAD_SKILL_TOOL_NAME,
    description=(
        "Apply one of Eulen's skills to the report you will write — for example a citation style "
        "the person asked for. Load a skill only when the person's request calls for it, never "
        "on a guess. One skill per category can be active, and one already active stays.\n\n"
        + skill_library.MENU
    ),
    parameters={
        "type": "object",
        "properties": {
            "skill": {
                "type": "string",
                "enum": [skill.id for skill in skill_library.WORK_SKILLS],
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
    "ALREADY_SEARCHED",
    "BLOCK_OVERHEAD",
    "EMPTY_QUERY_NOTICE",
    "LOAD_SKILL_TOOL_DEFINITION",
    "LOAD_SKILL_TOOL_NAME",
    "NOTHING_FOUND",
    "QUERIES_PER_TASK",
    "QUERY_BUDGET_EXHAUSTED",
    "RESULTS_PER_QUERY",
    "RESULT_BUDGET_EXHAUSTED",
    "ROUND_ALLOWANCE_USED",
    "ROUND_ROOM_USED",
    "SCHOLARLY_SOURCES",
    "SEARCH_FAILED",
    "SEARCH_TIMEOUT_MARGIN_SECONDS",
    "SEARCH_TOOL_DEFINITION",
    "SEARCH_TOOL_NAME",
    "ActiveSkills",
    "EmbedFn",
    "ResearchBudget",
    "SearchContext",
    "SearchObserver",
    "build_search_tool",
    "build_skill_tool",
    "evidence_of",
    "passage_cost",
    "run_searches",
    "search_key",
    "skill_notice",
]
