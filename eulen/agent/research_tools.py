"""Deep Research's one tool: search, over the same hierarchy Chat grounds against
(§12.1, §12.3, §14.4).

## Model Experience

**Model-visible text:** the tool's `name`/`description`/`parameters` declaration
(costed and reviewed under `inference/tools.py`'s own block), and each call's result —
`eulen/knowledge/passages.py::render`'s numbered passage block, or one of the honest
notices below when a query is empty, redundant, or the run's own hidden budget is spent.

**Token effect:** proportional to how many searches a run actually makes, each one
already bounded by `deep_research_search_result_budget` and
`deep_research_output_character_budget` — the hidden budgets this module enforces so
that the tool's own schema never has to change to express a tighter one (§14.4).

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

**A round-robin merge across queries, not concatenate-and-truncate** (§14.4). Query
budget, result-count budget and output-character budget are tracked on one
`ResearchBudget` shared across a whole run, and results merge fairly across queries
already made rather than letting the first query exhaust the budget for every one
after it — the same reasoning §14.4 gives for why a hidden budget beats a model-facing
one: better coverage per token, and a tool schema that never has to change.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from eulen.accounts.ledger import ModelCall
from eulen.accounts.models import Language
from eulen.agent.toolloop import ToolExecution
from eulen.inference.tools import ToolDefinition
from eulen.knowledge import passages, retrieval
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.passages import Passage
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.sources import SourceRequest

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


@dataclass(slots=True)
class ResearchBudget:
    """§14.4's hidden, non-model-facing budgets, shared across one Deep Research run.

    Never exposed on the tool's schema — see this module's docstring — and never reset
    mid-run: a run's budgets are consumed once, in the order queries actually arrive.

    **Also the run's passage collector.** The tool loop only ever sees rendered text —
    that is all a model-facing tool result can be — so the structured `Passage`
    objects a search actually found have nowhere else to live for the synthesis pass
    to build the run's final, deduplicated bibliography from (§10.12). Collected here
    rather than parsed back out of a rendered string, which would be lossy and fragile
    for something citation verification depends on being exact.
    """

    queries_remaining: int
    results_remaining: int
    characters_remaining: int
    gathered: dict[uuid.UUID, Passage] = field(default_factory=dict)
    """Every distinct passage found this run, keyed by chunk id — deduplicated as a
    side effect of the key, since the same chunk can surface from more than one query."""

    def take_query(self) -> bool:
        if self.queries_remaining <= 0:
            return False
        self.queries_remaining -= 1
        return True

    def take_results(self, count: int) -> int:
        """How many of `count` results this budget can still afford, taken now."""
        granted = min(count, self.results_remaining)
        self.results_remaining -= granted
        return granted

    def take_characters(self, rendered: str) -> str:
        """`rendered`, truncated to what remains of the character budget.

        Truncated from the end rather than refused outright: a partial passage block is
        still readable, and a search that found something is better answered thin than
        not at all."""
        if len(rendered) <= self.characters_remaining:
            self.characters_remaining -= len(rendered)
            return rendered
        allowed = max(0, self.characters_remaining)
        self.characters_remaining = 0
        return rendered[:allowed]


QUERY_BUDGET_EXHAUSTED: Final = (
    "The search budget for this task has been used up. Write your answer from what "
    "you have already found."
)
RESULT_BUDGET_EXHAUSTED: Final = (
    "The result budget for this task is exhausted, so this search was not run. Write "
    "your answer from what you have already found."
)
EMPTY_QUERY_NOTICE: Final = "A search query cannot be empty."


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


async def _run_search(
    args: dict[str, Any],
    *,
    knowledge: KnowledgeRuntime,
    context: SearchContext,
    budget: ResearchBudget,
) -> str:
    query = str(args.get("query", "")).strip()
    if not query:
        return EMPTY_QUERY_NOTICE
    if not budget.take_query():
        return QUERY_BUDGET_EXHAUSTED

    embedding: tuple[float, ...] | None = None
    if context.embed is not None:
        embedded = await context.embed(query)
        if context.record is not None:
            for call in embedded.calls:
                context.record(call)
        vector = embedded.vectors[0] if embedded.vectors else None
        embedding = tuple(vector) if vector is not None else None

    wanted = budget.take_results(RESULTS_PER_QUERY)
    if wanted <= 0:
        return RESULT_BUDGET_EXHAUSTED

    request = SourceRequest(
        query=query,
        language=context.language,
        embedding=embedding,
        wanted=wanted,
        deadline_seconds=context.descent_seconds,
        university_id=context.university_id,
        major_id=context.major_id,
        user_id=context.user_id,
        reservation_id=context.reservation_id,
        shared=context.shared,
        background=True,
    )
    grounding = await retrieval.descend(
        knowledge.registry,
        request=request,
        budget=knowledge.budget(),
        eligible=None,
        top_k=wanted,
    )
    for passage in grounding.passages:
        budget.gathered.setdefault(passage.chunk_id, passage)

    rendered = passages.block(grounding.passages, grounding.states())
    if rendered is None:
        rendered = "Nothing was found for this query."
    return budget.take_characters(rendered)


def build_search_tool(
    knowledge: KnowledgeRuntime, *, context: SearchContext, budget: ResearchBudget
) -> ToolExecution:
    """One Deep Research run's search tool, closed over its own budget and context.

    A fresh `ToolExecution` per run rather than a shared one, because `budget` is
    mutable, per-run state (§14.4) — sharing it across concurrent runs would let one
    student's research exhaust a budget meant for another's.
    """

    async def run(args: dict[str, Any]) -> str:
        return await _run_search(args, knowledge=knowledge, context=context, budget=budget)

    return ToolExecution(
        definition=SEARCH_TOOL_DEFINITION,
        run=run,
        timeout_seconds=context.descent_seconds + SEARCH_TIMEOUT_MARGIN_SECONDS,
        counts_toward_repeat_guard=True,
    )


def language_of(language: Language) -> str:
    """The BCP-47 subtag `SourceRequest.language` wants, from the account's own
    preference — the same fallback an ordinary turn uses absent a per-turn detection
    (§7.8, §10.5)."""
    return language.value


__all__ = [
    "QUERY_BUDGET_EXHAUSTED",
    "RESULTS_PER_QUERY",
    "RESULT_BUDGET_EXHAUSTED",
    "SEARCH_TIMEOUT_MARGIN_SECONDS",
    "SEARCH_TOOL_DEFINITION",
    "SEARCH_TOOL_NAME",
    "EmbedFn",
    "ResearchBudget",
    "SearchContext",
    "build_search_tool",
    "language_of",
]
