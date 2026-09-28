"""The ADD / UPDATE / DELETE / NOOP judge, run off the response path (§11.3, §11.8,
§21.5).

## Model Experience

**Model-visible text:** `EXTRACTION_INSTRUCTION` below, appended as one trailing user
message to the turn's own unchanged prefix, plus the candidate facts already held about
the student so the judge can compare rather than guess.

**Token effect:** roughly 200 tokens of instruction plus the existing facts it is asked
to compare against — bounded by `COMPARISON_LIMIT`, so on the order of 350 tokens on a
turn that fires. It runs on the internal reasoning rung (§9.5) because judgement here is
classification, not reasoning, and it is charged exactly to the triggering turn's
retention (§18.6) rather than metered as a student-visible action.

**KV cache effect:** none, and that is the point of the shape. §9.4's rule is that
auxiliary calls **append, never prepend** — this replays the turn's unchanged system
prompt and history and adds one trailing message, so the shared prefix in front of it
stays cached. Prepending, or introducing a distinct system prompt for the judge, would
invalidate the cache before the shared content on every turn that produced a memory.

---

**The write path is a security boundary, not a convenience** (§11.8, §21.5). Memory
poisoning produces slow behavioural drift rather than the immediate anomalies single-turn
injection causes, and ordinary injection defences do not cover it. So the rule is
structural rather than advisory: **only the student's own authored turns are candidates.**
`candidate_from` below accepts a `Message` and refuses any role but `user`, which means
an assistant turn, a tool result, or anything that arrived from a fetched document cannot
reach the extractor even by a caller's mistake.

**Idempotent per `source_turn_id`** (§11.3). The claim is a single conditional `UPDATE`
on `messages.memory_extracted_at`, so an at-least-once retry (§24.3) finds nothing to
claim and does nothing. A NOOP is recorded as decisively as an ADD — without that, the
cheapest possible outcome would be the one that re-ran forever.

**Never blocking the response** (§11.3, §11.6). Nothing here runs inside a turn; the job
is enqueued after the answer has been streamed, and a failure costs a fact rather than an
answer.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.chat.models import Message as MessageRow
from eulen.chat.models import MessageRole
from eulen.memory import service
from eulen.memory.models import MemoryCategory, UserMemory

logger = logging.getLogger(__name__)

COMPARISON_LIMIT: Final = 20
"""How many existing facts the judge is shown to compare against.

Bounded because the comparison is the expensive half and because a judge shown two
hundred facts is a judge asked to read a document. Twenty is comfortably more than the
number that could plausibly conflict with one turn, and the selection is the most
recently updated — the facts most likely to be the ones a new statement revises.
"""

EXTRACTION_INSTRUCTION: Final = (
    "Consider only what the student said in their most recent message. Decide whether it "
    "contains a durable fact worth remembering about them — something that would still "
    "be useful weeks from now, such as what they study, how they prefer answers, or what "
    "they are working toward. Passing details, the content of their question, and "
    "anything you inferred rather than were told are not durable facts.\n\n"
    "Compare any such fact against what is already remembered, listed above. Then choose "
    "exactly one action: add a new fact, update an existing one that is now wrong or "
    "incomplete, mark an existing one superseded because it no longer holds, or do "
    "nothing. Doing nothing is the right answer most of the time.\n\n"
    "Write any fact in plain language, in one sentence, as a statement about the student."
)
"""§11.3's judgement, as the instruction that produces it.

Three sentences of definition before the choice, because the failure mode of an
extraction step is not choosing wrongly among four actions — it is treating the content
of a question as a fact about the person who asked it. "Doing nothing is the right answer
most of the time" is there for the same reason: an extractor rewarded for finding
something finds something on every turn, and a store that grows on every turn is the one
§11.5's ceiling exists to bound.
"""


class MemoryAction(StrEnum):
    """§11.3's four outcomes."""

    ADD = "add"
    UPDATE = "update"
    DELETE = "delete"
    """The judge's own name for §11.3's *system*-initiated resolution.

    It resolves to `supersede`, never to a row deletion. §4.6's hard delete belongs to the
    student pressing a button in the panel; a model's judgement that a fact has gone stale
    is a different operation with a different actor, and the audit trail is the whole
    reason the distinction exists.
    """

    NOOP = "noop"


class MemoryJudgement(BaseModel):
    """The structured output §9.6's stack validates the judge's answer into."""

    action: MemoryAction
    content: str | None = Field(
        default=None,
        description="The fact, in plain language, for add and update. Null otherwise.",
    )
    category: MemoryCategory | None = Field(
        default=None, description="Which kind of fact this is, for add and update."
    )
    target_id: uuid.UUID | None = Field(
        default=None,
        description="Which existing fact update or delete applies to. Null otherwise.",
    )


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the lifecycle did, for the caller's log and for the tests."""

    action: MemoryAction
    memory: UserMemory | None = None
    skipped: bool = False
    """True where the turn had already been processed, so nothing ran (§11.3)."""


def candidate_from(message: MessageRow) -> str | None:
    """The extractable text of a turn, or `None` where there is none (§11.8).

    **The security boundary, as a function that cannot be talked out of it.** Only a
    `user` role message is a candidate: §11.8 is explicit that content arriving from an
    externally fetched document or a tool result is never a memory-extraction candidate,
    and the roles that carry such content are exactly the ones refused here.

    A caller cannot pass a document's text directly either, because the parameter is a
    persisted message row rather than a string — the type is part of the boundary.
    """
    if message.role is not MessageRole.USER:
        return None
    if message.deleted_at is not None:
        # A student who deleted a turn has withdrawn it from Eulen's view of them
        # (§7.4), and extracting a lasting fact from it afterwards would be the one
        # place soft delete failed to mean what it says.
        return None
    content = message.content.strip()
    return content or None


async def claim(session: AsyncSession, message_id: uuid.UUID, at: datetime) -> bool:
    """Claim a turn for extraction, or report that it was already claimed (§11.3).

    One conditional `UPDATE`, which is the whole of the idempotency guarantee: two workers
    racing on the same turn produce one winner, and a retried job finds nothing to claim.
    Testing and setting in separate statements would leave exactly the window that makes a
    duplicated fact possible.
    """
    result = await session.execute(
        update(MessageRow)
        .where(MessageRow.id == message_id, MessageRow.memory_extracted_at.is_(None))
        .values(memory_extracted_at=at)
        .returning(MessageRow.id)
    )
    await session.flush()
    # `RETURNING` rather than `rowcount`: the driver's row count is typed as optional on
    # a generic `Result`, and a claim that cannot be read back is a claim nobody can act
    # on. One row means this worker won it; none means somebody already had.
    return result.scalars().first() is not None


def comparison_set(memories: Sequence[UserMemory]) -> tuple[UserMemory, ...]:
    """The existing facts the judge is shown, most recently updated first."""
    return tuple(memories[:COMPARISON_LIMIT])


def render_comparison(memories: Sequence[UserMemory]) -> str:
    """The existing facts, as the judge reads them.

    Each carries its id, because `update` and `delete` name one and a judge that could
    not address a fact could only ever add.
    """
    if not memories:
        return "Nothing is remembered about this student yet."
    lines = [f"- ({memory.id}) [{memory.category.value}] {memory.content}" for memory in memories]
    return "Already remembered about this student:\n" + "\n".join(lines)


async def apply(
    session: AsyncSession,
    user_id: uuid.UUID,
    judgement: MemoryJudgement,
    *,
    source_turn_id: uuid.UUID,
    existing: Sequence[UserMemory],
) -> Outcome:
    """Carry out one judgement (§11.3).

    Every branch validates the judge's answer against what actually exists before acting.
    A model that named a fact belonging to another student, or one that has since been
    deleted, is a model whose answer is discarded — the row set is the authority and the
    judgement is a proposal about it.
    """
    by_id = {memory.id: memory for memory in existing}

    if judgement.action is MemoryAction.ADD and judgement.content:
        if len(existing) >= service.PER_USER_CEILING:
            # At the ceiling, the least recently relevant fact makes room. Superseded
            # rather than deleted, because this is a system-initiated resolution (§11.3).
            await service.supersede(session, existing[-1])
        memory = await service.add(
            session,
            user_id,
            content=judgement.content,
            category=judgement.category or MemoryCategory.PROFILE_FACT,
            source_turn_id=source_turn_id,
        )
        return Outcome(action=MemoryAction.ADD, memory=memory)

    if judgement.action is MemoryAction.UPDATE and judgement.content:
        target = by_id.get(judgement.target_id) if judgement.target_id else None
        if target is None:
            logger.info("Memory update named no existing fact; treated as a no-op")
            return Outcome(action=MemoryAction.NOOP)
        return Outcome(
            action=MemoryAction.UPDATE,
            memory=await service.edit(session, target, content=judgement.content),
        )

    if judgement.action is MemoryAction.DELETE:
        target = by_id.get(judgement.target_id) if judgement.target_id else None
        if target is None:
            logger.info("Memory supersession named no existing fact; treated as a no-op")
            return Outcome(action=MemoryAction.NOOP)
        # A model's judgement is never a hard delete (§4.6, §11.3).
        return Outcome(action=MemoryAction.DELETE, memory=await service.supersede(session, target))

    return Outcome(action=MemoryAction.NOOP)


def instruction_message(memories: Sequence[UserMemory]) -> str:
    """The single trailing user message the judge is asked with (§9.4, §32.32).

    One message, appended. The turn's own system prompt and history are replayed
    unchanged in front of it, which is what keeps the prefix cached — see this module's
    `Model Experience` block.
    """
    return f"{render_comparison(memories)}\n\n{EXTRACTION_INSTRUCTION}"


def now() -> datetime:
    """The claim instant. Named so a test can compare against it without patching time."""
    return datetime.now(UTC)
