"""Assistant drafting into a Writer document — §16.2's "Eulen drafts *with* the student"
(§16.2, §16.4, §32.54).

**What this is, and what it deliberately is not.** The student asks for a change in their own
words — "add a paragraph on the Krebs cycle", "turn these notes into bullet points" — and the
assistant writes the whole revised document back, which becomes one more revision with
`origin=assistant`. It is not a chat turn and produces no message: §16.2's interaction model
is that suggestions and edits *appear in the document*, so the document is where the result
lives and the revision history is what makes it attributable and reversible.

**The model is asked for the whole document, not a patch.** §32.54 requires structured content
"never a rendered blob", and the three editors' schemas (`writer_content.py`) are what makes
export, citation anchoring and diffing tractable. Re-emitting the whole document means every
draft passes `writer_content.validate` and `writer._verify_citations` unchanged — the same two
gates a student's own edit passes — so an assistant edit cannot reach a revision by a path a
student's edit could not.

**A draft that does not validate is refused, and nothing is written.** The model's answer is
parsed into the document's own content model before a revision exists; a malformed diagram, an
over-long run or a fabricated citation fails the write exactly as it would for a student. The
call was made and is charged (§18.5) — a generation that produced unusable output is Eulen's
failure to produce — but the document is untouched.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import refusal_error
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, ReasoningTemperature
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import MeteredInference, request_bound
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.workspace import writer, writer_content
from eulen.workspace.models import Document, RevisionOrigin

logger = logging.getLogger(__name__)

DRAFT_TEMPERATURE: Final = ReasoningTemperature.LOW
"""Fixed low, as every task-shaped call in this codebase is (`tasks.TASK_TEMPERATURE`,
`recap.RECAP_TEMPERATURE`). `Purpose.AGENT_TASK` is not in `UNREASONED_PURPOSES`, so a
temperature is required rather than optional (`eulen/inference/reasoning.py`)."""

MAX_INSTRUCTION_CHARACTERS: Final = 2_000
"""The longest instruction one draft accepts.

Not a style rule: the instruction becomes part of a prompt whose cost is held *before* the
call is made, so an unbounded one is an unbounded hold on the student's own window."""


class DraftRefusedError(ValueError):
    """The assistant's draft could not be used — it did not parse, or it failed the same
    validation a student's own edit would have failed."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


async def draft_document(
    database: Database,
    session: AsyncSession,
    *,
    metered: MeteredInference,
    subscription: Subscription,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    instruction: str,
    language: Language,
    diagram_max_characters: int,
) -> Document:
    """Draft one revision of a document from `instruction`, as the assistant (§16.2).

    Held before the call and charged exactly after it, through the same `Action.AGENT_TASK`
    and the same admission every other model call uses (§18.5, §20.2). The revision is written
    with `origin=assistant`; `generation_id` stays null because this is not a chat generation
    and a reference to one would make the column mean two different things.

    `database` is where the *hold* is taken, and `session` is the caller's transaction, which
    is what commits the revision. They are separate for the reason `LibraryIndexer` separates
    them: the hold must commit on its own, or a charge could be rolled back with a failed
    write and the student would have had the model call for free.

    Raises `DraftRefusedError` where the answer cannot be used; the document is untouched.
    """
    document = await writer.get_document(session, owner_user_id, document_id)
    if len(instruction) > MAX_INSTRUCTION_CHARACTERS:
        raise DraftRefusedError("the instruction is longer than a draft accepts.")
    current = writer_content.validate(
        document.kind, document.content, diagram_max_characters=diagram_max_characters
    )
    request = _request(
        document=document, current=current, instruction=instruction, language=language
    )

    now = datetime.now(UTC)
    async with database.session() as hold_session:
        admission = await metered.credits.reserve(
            hold_session,
            subscription,
            action=Action.AGENT_TASK,
            now=now,
            hold=hold_credits(usd_of(request_bound(metered.credits, metered.client, request, now))),
        )
    if admission.reservation is None:
        raise refusal_error(admission)

    parser = writer_content.CONTENT_MODEL[document.kind]
    async with metered.adopt(subscription, admission.reservation) as turn:
        result = await turn.parse(request, parser)

    try:
        return await writer.update_document(
            session,
            owner_user_id,
            document_id,
            content=_as_content(result.value),
            origin=RevisionOrigin.ASSISTANT,
            diagram_max_characters=diagram_max_characters,
        )
    except (writer_content.ContentValidationError, writer.CitationVerificationError) as error:
        raise DraftRefusedError(str(error)) from error


def _as_content(model: BaseModel) -> dict[str, Any]:
    """A parsed model as the JSON the row stores."""
    dumped = model.model_dump(mode="json")
    if not isinstance(dumped, dict):  # pragma: no cover — every CONTENT_MODEL value is one
        raise DraftRefusedError("the assistant produced content that is not an object.")
    return dumped


def _request(
    *, document: Document, current: BaseModel, instruction: str, language: Language
) -> InferenceRequest:
    """One structured call asking for the revised document in its own schema (§16.2).

    `region_a` is the stable prefix every prose surface carries, so the assistant's identity,
    safety and diagram rules are the ones already written for it rather than a second copy
    that could drift. The schema is not restated here: `Turn.parse` appends the response
    model's own JSON schema as a trailing user message, so the shape the model is asked for
    and the shape this code validates against are the same object.
    """
    return InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(_instruction_message(document, current, instruction)),
        ),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, DRAFT_TEMPERATURE),
    )


def _instruction_message(document: Document, current: BaseModel, instruction: str) -> str:
    """The student's request, with the document it applies to in front of it.

    The document goes in as the JSON it is stored as, so the assistant edits the same
    structure the row holds rather than a rendering of it. The kind is named so the model
    knows which of the three schemas it is answering in.
    """
    return (
        f"The student is editing a Writer {document.kind.value} document titled "
        f"{document.title!r}. Its current content is below, as JSON.\n\n"
        f"```json\n{current.model_dump_json(indent=2)}\n```\n\n"
        f"Rewrite the document with this change made: {instruction}\n\n"
        "Return the complete revised document in the same JSON shape — every block, not only "
        "the ones you changed. Keep the text and citations the change does not concern, and do "
        "not invent a citation: only cite a passage that is already cited here, quoting it "
        "exactly."
    )


__all__ = [
    "DRAFT_TEMPERATURE",
    "MAX_INSTRUCTION_CHARACTERS",
    "DraftRefusedError",
    "draft_document",
]
