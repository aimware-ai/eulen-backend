"""A Deep Research run's resumable state, serialised (§12.3, founder 2026-10-13).

**"Durable, resumable" has to survive the worker, not only the client.** The run's own row
already outlives an HTTP request; what did not outlive a crashed or redeployed worker was the
*work* the run had done — the plan, the batches, the passages gathered, the calls made — all of
which lived in local variables. A run redelivered after a crash therefore started again from
its first call, re-spending the provider and the student's budget on work already done, and a
run whose `settle` failed was never charged for what it did deliver.

This module is what makes the state cross that boundary: `ResearchCheckpoint` is everything a
run needs to continue from `batches_completed`, dumped to `deep_research_runs.checkpoint` after
each batch and read back when the run is picked up again. Resuming from it makes **no** call the
run had already made: completed batches are not re-run, the plan is not re-asked, and the calls
the run had already made are re-seeded onto the resumed `Turn` (`Turn.record_call`) so the
settlement that eventually closes the run prices them exactly once (§18.6) rather than losing
them and leaving Eulen to absorb work the student was given.

**The report is checkpointed too** (founder, 2026-10-13). The synthesis and any citation
regeneration are model calls the run pays for, so the text they produced is written here as it
returns and a resume reuses it rather than spending the call again. Delivery is made idempotent a
different way — by the run's own `message_id`, written in the same transaction as the message
(`deep_research._deliver`) — because a checkpoint cannot commit a message. A run that reaches a
terminal state has its checkpoint cleared once it has settled, so the ordinary redelivery of a
finished run is a no-op rather than a resume; a run whose settlement a crash interrupted still
reads it, to price the calls the report made.

**The calls are `Recorded`, not bare `ModelCall`s.** Each carries its attribution and cause, so a
resume re-seats a citation regeneration as Eulen's own cost rather than as the student's (§18.9),
and `credits.price_calls` — the only reader — takes exactly this type.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from eulen.accounts.credits import Recorded
from eulen.accounts.ledger import ModelCall, Purpose
from eulen.accounts.metering import AbsorbedCause, Attribution
from eulen.agent.research_tools import ResearchBudget
from eulen.agent.stopcondition import RunTermStatistics
from eulen.inference.wire import Message as WireMessage
from eulen.inference.wire import ToolCall, WireRole
from eulen.knowledge.passages import Passage


def _dump_message(message: WireMessage) -> dict[str, Any]:
    """One wire message as JSON, preserving everything a replay needs (§9.3).

    A Deep Research transcript carries no attachments — its messages are the region-A prefix,
    the query, batch instructions, the assistant's tool-call turns, tool results and the
    assistant's own notes — so those are not represented here.
    """
    payload: dict[str, Any] = {"role": message.role.value, "content": message.content}
    if message.reasoning_content is not None:
        payload["reasoning_content"] = message.reasoning_content
    if message.tool_calls:
        payload["tool_calls"] = [
            {"id": call.id, "name": call.name, "arguments": call.arguments}
            for call in message.tool_calls
        ]
    if message.tool_call_id is not None:
        payload["tool_call_id"] = message.tool_call_id
    return payload


def _load_message(payload: Mapping[str, Any]) -> WireMessage:
    role = WireRole(payload["role"])
    if role is WireRole.SYSTEM:
        return WireMessage.system(str(payload["content"]))
    if role is WireRole.USER:
        return WireMessage.user(str(payload["content"]))
    if role is WireRole.TOOL:
        return WireMessage.tool_result(
            tool_call_id=str(payload["tool_call_id"]), content=str(payload["content"])
        )
    return WireMessage.assistant(
        str(payload["content"]),
        reasoning_content=payload.get("reasoning_content"),
        tool_calls=tuple(
            ToolCall(id=str(call["id"]), name=str(call["name"]), arguments=str(call["arguments"]))
            for call in payload.get("tool_calls", ())
        ),
    )


def _dump_passage(passage: Passage) -> dict[str, Any]:
    return {
        "chunk_id": str(passage.chunk_id),
        "document_id": str(passage.document_id),
        "document_title": passage.document_title,
        "text": passage.text,
        "disclosure": passage.disclosure,
        "score": passage.score,
        "page": passage.page,
        "bbox": dict(passage.bbox) if passage.bbox is not None else None,
    }


def _load_passage(payload: Mapping[str, Any]) -> Passage:
    bbox = payload.get("bbox")
    return Passage(
        chunk_id=uuid.UUID(str(payload["chunk_id"])),
        document_id=uuid.UUID(str(payload["document_id"])),
        document_title=str(payload["document_title"]),
        text=str(payload["text"]),
        disclosure=str(payload["disclosure"]),
        score=float(payload["score"]),
        page=payload.get("page"),
        bbox=dict(bbox) if bbox is not None else None,
    )


def _dump_recorded(recorded: Recorded) -> dict[str, Any]:
    """One recorded call, so a resumed run's settlement prices it exactly and to the right
    payer (§18.6, §18.9).

    The `step_key` travels with it: `ledger.write_lines` is idempotent on it, so a call that
    somehow reached the ledger before the crash is written once, not twice. The attribution
    and cause travel too, so a citation regeneration the run made is re-seated as Eulen's own
    cost on the resume rather than becoming the student's.
    """
    call = recorded.call
    return {
        "purpose": call.purpose.value,
        "model_requested": call.model_requested,
        "occurred_at": call.occurred_at.isoformat(),
        "input_tokens": call.input_tokens,
        "cached_input_tokens": call.cached_input_tokens,
        "output_tokens": call.output_tokens,
        "model_served": call.model_served,
        "provider_request_id": call.provider_request_id,
        "estimated": call.estimated,
        "step_key": call.step_key,
        "attribution": recorded.attribution.value,
        "cause": recorded.cause.value if recorded.cause is not None else None,
    }


def _load_recorded(payload: Mapping[str, Any]) -> Recorded:
    cause = payload.get("cause")
    return Recorded(
        call=ModelCall(
            purpose=Purpose(str(payload["purpose"])),
            model_requested=str(payload["model_requested"]),
            occurred_at=datetime.fromisoformat(str(payload["occurred_at"])).astimezone(UTC),
            input_tokens=int(payload.get("input_tokens", 0)),
            cached_input_tokens=int(payload.get("cached_input_tokens", 0)),
            output_tokens=int(payload.get("output_tokens", 0)),
            model_served=payload.get("model_served"),
            provider_request_id=payload.get("provider_request_id"),
            estimated=bool(payload.get("estimated", False)),
            step_key=str(payload["step_key"]),
        ),
        attribution=Attribution(str(payload.get("attribution", Attribution.STUDENT.value))),
        cause=AbsorbedCause(str(cause)) if cause is not None else None,
    )


@dataclass(frozen=True, slots=True)
class ResearchCheckpoint:
    """Everything a partially-run Deep Research run needs to continue (§12.3)."""

    batches_completed: int
    planned: bool
    angles: tuple[str, ...]
    stop_reason: str | None
    """The reason the research loop ended, once it has: `saturated`, `credit_ceiling`,
    `batch_ceiling` or `cancelled`, or null while batches are still to run. It is what keeps
    a resume from re-running the batch after the one that stopped the loop — a run that broke
    on saturation would otherwise re-enter the loop and spend one more call."""

    transcript: tuple[WireMessage, ...]
    gathered: tuple[Passage, ...]
    queries_remaining: int
    results_remaining: int
    characters_remaining: int
    seen_terms: frozenset[str]
    document_terms: tuple[frozenset[str], ...]
    initial_new_term_rate: int | None
    last_new_term_rate: int
    calls: tuple[Recorded, ...]
    """Every call the run made, with who pays for it — what a resume re-seats onto its `Turn`
    so the settlement prices the whole run exactly once and to the right payer (`Turn.restore`)."""

    report: str | None = None
    """The report text as far as it has been written, or null before the synthesis call.

    **What makes the report itself crash-safe** (founder, 2026-10-13). The synthesis and any
    citation regeneration are model calls the run pays for, so a crash after one of them must not
    spend it again: the latest text is written here and a resumed attempt reuses it rather than
    re-calling. `report_attempts` counts the citation passes already decided, and `report_done`
    says the loop finished (verification passed, or the citations were stripped), after which only
    delivery remains."""

    report_attempts: int = 0
    """How many of the run's citation passes have already been decided, so a resume continues the
    verification loop rather than restarting it."""

    report_done: bool = False
    """Whether the report is final — verified or stripped — and only delivery is left. The
    delivered message id is not here: it is written on the run's own row in the same transaction
    as the delivery (`deep_research_runs.message_id`), which is what makes delivery idempotent."""

    def dump(self) -> dict[str, Any]:
        return {
            "batches_completed": self.batches_completed,
            "planned": self.planned,
            "angles": list(self.angles),
            "stop_reason": self.stop_reason,
            "transcript": [_dump_message(message) for message in self.transcript],
            "gathered": [_dump_passage(passage) for passage in self.gathered],
            "queries_remaining": self.queries_remaining,
            "results_remaining": self.results_remaining,
            "characters_remaining": self.characters_remaining,
            "seen_terms": sorted(self.seen_terms),
            "document_terms": [sorted(terms) for terms in self.document_terms],
            "initial_new_term_rate": self.initial_new_term_rate,
            "last_new_term_rate": self.last_new_term_rate,
            "calls": [_dump_recorded(recorded) for recorded in self.calls],
            "report": self.report,
            "report_attempts": self.report_attempts,
            "report_done": self.report_done,
        }

    @classmethod
    def of(
        cls,
        *,
        batches_completed: int,
        planned: bool,
        angles: Sequence[str],
        stop_reason: str | None,
        transcript: Sequence[WireMessage],
        budget: ResearchBudget,
        stats: RunTermStatistics,
        calls: Sequence[Recorded],
        report: str | None = None,
        report_attempts: int = 0,
        report_done: bool = False,
    ) -> ResearchCheckpoint:
        """A checkpoint of a run's live state — what `execute` writes after each batch."""
        return cls(
            batches_completed=batches_completed,
            planned=planned,
            angles=tuple(angles),
            stop_reason=stop_reason,
            transcript=tuple(transcript),
            gathered=tuple(budget.gathered.values()),
            queries_remaining=budget.queries_remaining,
            results_remaining=budget.results_remaining,
            characters_remaining=budget.characters_remaining,
            seen_terms=frozenset(stats.seen_terms),
            document_terms=tuple(frozenset(terms) for terms in stats.document_terms),
            initial_new_term_rate=stats.initial_new_term_rate,
            last_new_term_rate=stats.last_new_term_rate,
            calls=tuple(calls),
            report=report,
            report_attempts=report_attempts,
            report_done=report_done,
        )

    @classmethod
    def blank(cls) -> ResearchCheckpoint:
        """An empty checkpoint, for a report stage reached with nothing to build on — a run
        written before this column existed, whose batch phase left no checkpoint. Only the report
        fields are read from here; everything the batches produced is already behind it."""
        return cls(
            batches_completed=0,
            planned=True,
            angles=(),
            stop_reason=None,
            transcript=(),
            gathered=(),
            queries_remaining=0,
            results_remaining=0,
            characters_remaining=0,
            seen_terms=frozenset(),
            document_terms=(),
            initial_new_term_rate=None,
            last_new_term_rate=0,
            calls=(),
        )

    def with_report(
        self,
        *,
        report: str,
        attempts: int,
        done: bool,
        calls: Sequence[Recorded],
    ) -> ResearchCheckpoint:
        """This checkpoint with the report stage advanced — the state a resume reads to pick the
        report up where it stopped, with the calls made so far so settlement prices them once
        (§18.6)."""
        return replace(
            self,
            report=report,
            report_attempts=attempts,
            report_done=done,
            calls=tuple(calls),
        )

    @classmethod
    def load(cls, payload: Mapping[str, Any] | None) -> ResearchCheckpoint | None:
        """Read a run's checkpoint, or `None` for a run that has none to resume from."""
        if not payload:
            return None
        return cls(
            batches_completed=int(payload["batches_completed"]),
            planned=bool(payload["planned"]),
            angles=tuple(str(angle) for angle in payload.get("angles", ())),
            stop_reason=payload.get("stop_reason"),
            transcript=tuple(_load_message(m) for m in payload.get("transcript", ())),
            gathered=tuple(_load_passage(p) for p in payload.get("gathered", ())),
            queries_remaining=int(payload["queries_remaining"]),
            results_remaining=int(payload["results_remaining"]),
            characters_remaining=int(payload["characters_remaining"]),
            seen_terms=frozenset(str(term) for term in payload.get("seen_terms", ())),
            document_terms=tuple(
                frozenset(str(term) for term in terms)
                for terms in payload.get("document_terms", ())
            ),
            initial_new_term_rate=payload.get("initial_new_term_rate"),
            last_new_term_rate=int(payload.get("last_new_term_rate", 0)),
            calls=tuple(_load_recorded(c) for c in payload.get("calls", ())),
            report=payload.get("report"),
            report_attempts=int(payload.get("report_attempts", 0)),
            report_done=bool(payload.get("report_done", False)),
        )

    def restore_budget(self) -> ResearchBudget:
        """The run's hidden budgets as they were when this checkpoint was taken (§14.4)."""
        budget = ResearchBudget(
            queries_remaining=self.queries_remaining,
            results_remaining=self.results_remaining,
            characters_remaining=self.characters_remaining,
        )
        for passage in self.gathered:
            budget.gathered[passage.chunk_id] = passage
        return budget

    def restore_statistics(self, query: str, *, language: str | None) -> RunTermStatistics:
        """The run's accumulated term statistics, so its stop signal continues from where it
        was rather than restarting from the first batch (§12.3)."""
        from eulen.agent.stopcondition import new_statistics

        stats = new_statistics(query, language=language)
        stats.seen_terms = set(self.seen_terms)
        stats.document_terms = [set(terms) for terms in self.document_terms]
        stats.initial_new_term_rate = self.initial_new_term_rate
        stats.last_new_term_rate = self.last_new_term_rate
        return stats


__all__ = ["ResearchCheckpoint"]
