"""What a Deep Research run has done so far, as data a restarted worker can resume from (§12.3,
§24.3).

A run is minutes of provider calls, and the worker that is making them can be stopped at any
point — a deploy, a crash, a lost lease. This is the record that makes that a pause rather than
a loss. It is written to `deep_research_runs.checkpoint` **in the same transaction as the round
it describes** (and, in the synthesis phase, as each draft of the report), fenced by the run's
lease, so what is stored is always a state the run really reached.

## What is stored, and what is rebuilt

- **Stored**: the thread's recent messages the run was admitted with (region C, read once at
  `start` so the run sends exactly what it was admitted with), whether the plan has been made,
  the tasks set and not yet run, every task that ran with its quoted findings and what it could
  not establish, every search made with the passages it showed, the run's remaining allowances,
  every passage shown with the round it was shown in, which rounds searched, the decision to
  stop once made, the report's latest draft, and how far along the run's activity trail all of
  that reaches.
- **Not stored**: what each task's own conversation said along the way. A task starts from the
  record above and not from another's transcript, so a resumed run needs nothing else.
- **Rebuilt**: the stop statistic (`stopcondition.RunTermStatistics`) is a pure function of the
  evidence of the rounds in order, so it is replayed rather than serialised. A statistic that
  was stored could drift from the evidence it summarises; one that is replayed cannot.

The spend of the run is deliberately **not** here. Every model call is written to the ledger the
moment it completes (`metered.Turn.enable_write_ahead`), because money must not depend on a
checkpoint being reached: a run that dies between a call and its round loses the round's
progress and none of its cost. What is here is when the state was stored (`saved_at`), which says
whose cost that is: the calls made since are made again by the run that resumes, so they are
Eulen's and the student pays for each once (`deep_research._claim`).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from eulen.agent.findings import Finding, Quote, ResearchTask, TaskRecord
from eulen.agent.research_tools import SEARCH_TOOL_NAME, ResearchBudget, search_key
from eulen.inference.wire import Message, ToolCall, WireRole
from eulen.knowledge.passages import Passage

VERSION: Final = 1


@dataclass(frozen=True, slots=True)
class RoundRecord:
    """One finished round: whether it searched, and which passages it was the first to show."""

    number: int
    searched: bool
    passage_ids: tuple[uuid.UUID, ...]
    coverage: float | None = None


@dataclass(slots=True)
class RunCheckpoint:
    """A run's resumable state. See the module docs."""

    dial: str | None = None
    """The student's reasoning dial as the run was started — fixed for the run, so a student who
    changes it mid-run does not change what the run they confirmed is sent at."""

    language: str | None = None
    context: list[Message] = field(default_factory=list)
    """The thread's recent messages, as region C, read when the run was admitted
    (`eulen/agent/context.py`). Part of the run's fixed prefix — ahead of the question — and of
    what its room under the cost ceiling was sized against, so it is stored rather than
    re-read: a message posted while the run waits must not change what the run sends."""

    origin: dict[str, str] | None = None
    """The scheduled-task occurrence that launched this run (`task_id`, `task_run_id`,
    `label`), or none for a run a student started. The run reports back to it when it ends
    (`deep_research._report_origin`)."""

    skills: list[str] = field(default_factory=list)
    """The skills the run follows, by identifier (§15.6): the student's, the plan's, and any the
    research loaded since (`research_tools.build_skill_tool`). They shape the report only: the
    searches run on the question alone, because a style instruction in a search query is search
    text (`deep_research._report`). Stored, so a resumed run writes the report its first executor
    would have."""

    read_private: bool = False
    """Whether any executor of this run searched while its thread was private, and so may have
    read the student's own material. A run that did delivers to the student's own copy if its
    thread has been shared since (`deep_research._Execution._complete`, §16.5.1)."""

    planned: bool = False
    rounds: list[RoundRecord] = field(default_factory=list)
    pending: list[ResearchTask] = field(default_factory=list)
    """The tasks set and not yet run. Stored when they are set, so a resumed run does the
    research that was planned rather than paying to plan it again."""

    tasks: list[TaskRecord] = field(default_factory=list)
    """Every task that ran, in order, with what it established (`findings.py`)."""

    searches: dict[str, tuple[uuid.UUID, ...] | None] = field(default_factory=dict)
    """Every search made, with the passages it showed (`ResearchBudget.asked`)."""

    queries_remaining: int | None = None
    results_remaining: int | None = None
    calls_remaining: int | None = None
    passages: list[Passage] = field(default_factory=list)
    stop: str | None = None
    """Why research ended, once decided: a `DeepResearchStopReason` value."""

    draft: str | None = None
    """The report as last written, before the citation check's final verdict."""

    draft_attempts: int = 0
    trail_seq: int = 0
    """The last step of the run's activity trail this state accounts for (`trail.py`). A resumed
    run redoes whatever came after it, so the steps after it are dropped when it resumes
    (`trail.rewind`) rather than shown twice."""

    saved_at: datetime | None = None
    """When this state was stored, or `None` before the run kept any work. No call is ever in
    flight as it is, so a call started later is not part of it."""

    stop_embeddings: dict[str, list[float]] = field(default_factory=dict)
    """Validated, normalised stopping vectors keyed by model and text digest. Stored as
    each call completes so recovery reuses the measurement without another paid call."""

    @property
    def rounds_done(self) -> int:
        return len(self.rounds)

    def capture(self, budget: ResearchBudget) -> None:
        """Take the run's allowances, shown passages and searches from the live budget."""
        self.queries_remaining = budget.queries_remaining
        self.results_remaining = budget.results_remaining
        self.calls_remaining = budget.calls_remaining
        self.passages = list(budget.gathered.values())
        self.searches = dict(budget.asked)

    def restore(self, budget: ResearchBudget) -> None:
        """Put the allowances, shown passages and searches back on a fresh budget. One that was
        never captured keeps the allowances it was built with."""
        if self.queries_remaining is not None:
            budget.queries_remaining = self.queries_remaining
        if self.results_remaining is not None:
            budget.results_remaining = self.results_remaining
        if self.calls_remaining is not None:
            budget.calls_remaining = self.calls_remaining
        rounds_of = {
            chunk_id: record.number for record in self.rounds for chunk_id in record.passage_ids
        }
        for passage in self.passages:
            budget.gathered[passage.chunk_id] = passage
            budget.shown_in_round[passage.chunk_id] = rounds_of.get(passage.chunk_id, 0)
        budget.asked.update(self.searches)

    def to_json(self) -> dict[str, Any]:
        return {
            "version": VERSION,
            "dial": self.dial,
            "language": self.language,
            "context": [message_to_json(message) for message in self.context],
            "origin": self.origin,
            "skills": list(self.skills),
            "read_private": self.read_private,
            "planned": self.planned,
            "rounds": [
                {
                    "number": record.number,
                    "searched": record.searched,
                    "passages": [str(chunk_id) for chunk_id in record.passage_ids],
                    "coverage": record.coverage,
                }
                for record in self.rounds
            ],
            "pending": [task.model_dump(mode="json") for task in self.pending],
            "tasks": [record_to_json(record) for record in self.tasks],
            "searches": [
                {
                    "query": query,
                    "passages": None if found is None else [str(chunk_id) for chunk_id in found],
                }
                for query, found in self.searches.items()
            ],
            "queries_remaining": self.queries_remaining,
            "results_remaining": self.results_remaining,
            "calls_remaining": self.calls_remaining,
            "passages": [passage_to_json(passage) for passage in self.passages],
            "stop": self.stop,
            "draft": self.draft,
            "draft_attempts": self.draft_attempts,
            "trail_seq": self.trail_seq,
            "saved_at": self.saved_at.isoformat() if self.saved_at is not None else None,
            "stop_embeddings": self.stop_embeddings,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> RunCheckpoint:
        """A checkpoint read back; an absent one is a run that has not begun.

        A checkpoint with no `context` is one written before region C travelled with a run, and
        is read as a run that carried none — which is what it did. One with no `read_private`
        was written before that was recorded: if it has finished rounds, nothing says they did
        not read the student's own material, so it is read as having done so — the default that
        can only keep a report private, never expose one."""
        if not data:
            return cls()
        if data.get("version") != VERSION:
            raise UnsupportedCheckpointError(data.get("version"))
        return cls(
            dial=data.get("dial"),
            language=data.get("language"),
            context=[message_from_json(item) for item in data.get("context", [])],
            origin=data.get("origin"),
            skills=[str(item) for item in data.get("skills", [])],
            read_private=bool(data.get("read_private", bool(data.get("rounds")))),
            planned=bool(data.get("planned", False)),
            rounds=[
                RoundRecord(
                    number=int(item["number"]),
                    searched=bool(item["searched"]),
                    passage_ids=tuple(uuid.UUID(value) for value in item["passages"]),
                    coverage=item.get("coverage"),
                )
                for item in data.get("rounds", [])
            ],
            pending=[ResearchTask.model_validate(item) for item in data.get("pending", [])],
            tasks=[record_from_json(item) for item in data.get("tasks", [])],
            searches=_searches_from_json(data),
            queries_remaining=data.get("queries_remaining"),
            results_remaining=data.get("results_remaining"),
            calls_remaining=data.get("calls_remaining"),
            passages=[passage_from_json(item) for item in data.get("passages", [])],
            stop=data.get("stop"),
            draft=data.get("draft"),
            draft_attempts=int(data.get("draft_attempts", 0)),
            trail_seq=int(data.get("trail_seq", 0)),
            saved_at=(datetime.fromisoformat(data["saved_at"]) if data.get("saved_at") else None),
            stop_embeddings=data.get("stop_embeddings", {}),
        )


class UnsupportedCheckpointError(ValueError):
    """A checkpoint written by a version of this code that this one cannot read."""

    def __init__(self, version: object) -> None:
        super().__init__(f"Unsupported checkpoint version {version!r}.")


def _searches_from_json(data: dict[str, Any]) -> dict[str, tuple[uuid.UUID, ...] | None]:
    """The searches a run made. A run started when a run was one long conversation kept them as
    the tool loop's repeat guard (`seen`: tool name and JSON arguments), with no record of what
    each found: they still count as made, so a run resumed across that change repeats none."""
    searches: dict[str, tuple[uuid.UUID, ...] | None] = {
        str(item["query"]): (
            None
            if item["passages"] is None
            else tuple(uuid.UUID(value) for value in item["passages"])
        )
        for item in data.get("searches", [])
    }
    for name, arguments in data.get("seen", []):
        if name != SEARCH_TOOL_NAME:
            continue
        try:
            query = json.loads(arguments)["query"]
        except (ValueError, TypeError, KeyError):
            continue
        searches.setdefault(search_key(str(query)), None)
    return searches


def record_to_json(record: TaskRecord) -> dict[str, Any]:
    return {
        "round": record.round,
        "task": record.task.model_dump(mode="json"),
        "finished": record.finished,
        "findings": [
            {
                "text": finding.text,
                "quotes": [
                    {"text": quote.text, "passage": str(quote.chunk_id)} for quote in finding.quotes
                ],
            }
            for finding in record.findings
        ],
        "missing": record.missing,
    }


def record_from_json(data: dict[str, Any]) -> TaskRecord:
    return TaskRecord(
        round=int(data["round"]),
        task=ResearchTask.model_validate(data["task"]),
        finished=bool(data["finished"]),
        findings=tuple(
            Finding(
                text=str(item["text"]),
                quotes=tuple(
                    Quote(text=str(quote["text"]), chunk_id=uuid.UUID(quote["passage"]))
                    for quote in item["quotes"]
                ),
            )
            for item in data["findings"]
        ),
        missing=str(data["missing"]),
    )


def message_to_json(message: Message) -> dict[str, Any]:
    return {
        "role": message.role.value,
        "content": message.content,
        "reasoning": message.reasoning_content,
        "tool_calls": [
            {"id": call.id, "name": call.name, "arguments": call.arguments}
            for call in message.tool_calls
        ],
        "tool_call_id": message.tool_call_id,
    }


def message_from_json(data: dict[str, Any]) -> Message:
    return Message(
        role=WireRole(data["role"]),
        content=str(data["content"]),
        reasoning_content=data.get("reasoning"),
        tool_calls=tuple(
            ToolCall(id=str(call["id"]), name=str(call["name"]), arguments=str(call["arguments"]))
            for call in data.get("tool_calls", [])
        ),
        tool_call_id=data.get("tool_call_id"),
    )


def passage_to_json(passage: Passage) -> dict[str, Any]:
    return {
        "chunk_id": str(passage.chunk_id),
        "document_id": str(passage.document_id),
        "title": passage.document_title,
        "text": passage.text,
        "disclosure": passage.disclosure,
        "score": passage.score,
        "page": passage.page,
        "bbox": dict(passage.bbox) if passage.bbox is not None else None,
        "tokens": passage.token_count,
        "retracted": passage.retracted,
    }


def passage_from_json(data: dict[str, Any]) -> Passage:
    return Passage(
        chunk_id=uuid.UUID(data["chunk_id"]),
        document_id=uuid.UUID(data["document_id"]),
        document_title=str(data["title"]),
        text=str(data["text"]),
        disclosure=str(data["disclosure"]),
        score=float(data["score"]),
        page=data.get("page"),
        bbox=data.get("bbox"),
        token_count=int(data.get("tokens", 0)),
        retracted=bool(data.get("retracted", False)),
    )


__all__ = [
    "VERSION",
    "RoundRecord",
    "RunCheckpoint",
    "UnsupportedCheckpointError",
    "message_from_json",
    "message_to_json",
    "passage_from_json",
    "passage_to_json",
    "record_from_json",
    "record_to_json",
]
