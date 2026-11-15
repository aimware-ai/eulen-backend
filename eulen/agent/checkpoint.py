"""What a Deep Research run has done so far, as data a restarted worker can resume from (§12.3,
§24.3).

A run is minutes of provider calls, and the worker that is making them can be stopped at any
point — a deploy, a crash, a lost lease. This is the record that makes that a pause rather than
a loss. It is written to `deep_research_runs.checkpoint` **in the same transaction as the round
it describes** (and, in the synthesis phase, as each draft of the report), fenced by the run's
lease, so what is stored is always a state the run really reached.

## What is stored, and what is rebuilt

- **Stored**: the thread's recent messages the run was admitted with (region C, read once at
  `start` so the hold covers exactly what every call is sent), whether the plan has been made,
  the transcript the model has been shown (so the next round continues the conversation it
  was in), the run's repeat guard, its remaining allowances, every passage shown with the round
  it was shown in, which rounds searched, the decision to stop once made, and the report's
  latest draft.
- **Rebuilt**: the stop statistic (`stopcondition.RunTermStatistics`) is a pure function of the
  evidence of the rounds in order, so it is replayed rather than serialised. A statistic that
  was stored could drift from the evidence it summarises; one that is replayed cannot.

The spend of the run is deliberately **not** here. Every model call is written to the ledger the
moment it completes (`metered.Turn.enable_write_ahead`), because money must not depend on a
checkpoint being reached: a run that dies between a call and its round loses the round's
progress and none of its cost.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Final

from eulen.agent.research_tools import ResearchBudget
from eulen.agent.toolloop import canonicalise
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
    changes it mid-run does not change what the run's hold was sized for."""

    language: str | None = None
    context: list[Message] = field(default_factory=list)
    """The thread's recent messages, as region C, read when the run was admitted
    (`eulen/agent/context.py`). Part of the run's fixed prefix — ahead of the question — and of
    what the opening hold was sized against, so it is stored rather than re-read: a message
    posted while the run waits must not change what the run sends, or what its hold covers."""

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
    transcript: list[Message] = field(default_factory=list)
    """Every message appended after the run's fixed prefix (region A, region C and the
    question)."""

    seen: list[tuple[str, str]] = field(default_factory=list)
    queries_remaining: int | None = None
    results_remaining: int | None = None
    calls_remaining: int | None = None
    passages: list[Passage] = field(default_factory=list)
    stop: str | None = None
    """Why research ended, once decided: a `DeepResearchStopReason` value."""

    draft: str | None = None
    """The report as last written, before the citation check's final verdict."""

    draft_attempts: int = 0
    stop_embeddings: dict[str, list[float]] = field(default_factory=dict)
    """Validated, normalised stopping vectors keyed by model and text digest. Stored as
    each call completes so recovery reuses the measurement without another paid call."""

    @property
    def rounds_done(self) -> int:
        return len(self.rounds)

    def capture(self, budget: ResearchBudget, seen: set[tuple[str, str]]) -> None:
        """Take the run's allowances, shown passages and repeat guard from the live objects."""
        self.queries_remaining = budget.queries_remaining
        self.results_remaining = budget.results_remaining
        self.calls_remaining = budget.calls_remaining
        self.passages = list(budget.gathered.values())
        self.seen = sorted(seen)

    def restore(self, budget: ResearchBudget) -> set[tuple[str, str]]:
        """Put the allowances and shown passages back on a fresh budget; return the repeat
        guard. A budget that was never captured keeps the allowances it was built with.

        The guard's identities are canonicalised again as they are read back, so one stored
        before `toolloop.canonicalise` folded case and whitespace still matches the same call
        spelled differently — a run resumed across that change does not pay for a repeat."""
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
        return {canonicalise(name, arguments) for name, arguments in self.seen}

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
            "transcript": [message_to_json(message) for message in self.transcript],
            "seen": [list(pair) for pair in self.seen],
            "queries_remaining": self.queries_remaining,
            "results_remaining": self.results_remaining,
            "calls_remaining": self.calls_remaining,
            "passages": [passage_to_json(passage) for passage in self.passages],
            "stop": self.stop,
            "draft": self.draft,
            "draft_attempts": self.draft_attempts,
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
            transcript=[message_from_json(item) for item in data.get("transcript", [])],
            seen=[(str(pair[0]), str(pair[1])) for pair in data.get("seen", [])],
            queries_remaining=data.get("queries_remaining"),
            results_remaining=data.get("results_remaining"),
            calls_remaining=data.get("calls_remaining"),
            passages=[passage_from_json(item) for item in data.get("passages", [])],
            stop=data.get("stop"),
            draft=data.get("draft"),
            draft_attempts=int(data.get("draft_attempts", 0)),
            stop_embeddings=data.get("stop_embeddings", {}),
        )


class UnsupportedCheckpointError(ValueError):
    """A checkpoint written by a version of this code that this one cannot read."""

    def __init__(self, version: object) -> None:
        super().__init__(f"Unsupported checkpoint version {version!r}.")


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
]
