"""Assistant drafting into a Writer document — §16.2's "Eulen drafts *with* the student"
(§16.2, §16.4, §32.54).

**What this is, and what it deliberately is not.** The student asks for a change in their own
words — "add a paragraph on the Krebs cycle", "turn these notes into bullet points" — and the
assistant writes it back, which becomes one more revision with `origin=assistant`. It is not a
chat turn and produces no message: §16.2's interaction model is that suggestions and edits
*appear in the document*, so the document is where the result lives and the revision history is
what makes it attributable and reversible.

**An edit is a change, and it may be scoped to one.** A `doc`'s block, a deck's slide or a
rectangle of a spreadsheet tab can be named as the target (`writer_content.EditTarget`), and the
assistant then answers with only that region, which is merged into the document. Two reasons,
and both are correctness rather than tidiness. The answer has to fit the model's output cap, so
a document too large to re-emit must be edited in pieces or not at all
(`WHOLE_DOCUMENT_CHARACTERS`); and a revision whose content is a whole document rewritten to
change one bullet is not a change anyone can review, which is what §32.54 asks the history to be.

**Every draft passes the gates a student's own edit passes.** The answer — whole document or one
region — is parsed into the content model, merged, and then written through
`writer.update_document`, so `writer_content.gate` and `writer._resolved_citations` run
unchanged. An assistant edit cannot reach a revision by a path a student's edit could not.

**Every edit is a row before it is a call.** `document_edit_requests` records what was asked, by
whom, scoped to what, and which revision came of it, so an assistant-authored revision is
attributable to a *request* and not only to the fact that the assistant made it. The row is also
the idempotency key: it is written and committed before the model call, so a retry finds it
instead of buying a second answer.

**The write happens inside the hold.** A draft Eulen could not store is a draft the student was
not charged for: a refusal inside the block releases the reservation whole and records what the
provider billed as Eulen's (`AbsorbedCause.FAILED_ACTION`). Writing after the block would charge
for an answer nothing came of.

## Model Experience

**Model-visible text:** Region A's stable prefix, then one user message (`_instruction_message`)
behind the instructions of the skills the draft follows (`services.skills.fold`, §15.6): the
document's kind and title; either the whole document as JSON (at most
`WHOLE_DOCUMENT_CHARACTERS`) or, for a targeted edit, its outline and the addressed region; the
student's instruction (at most `MAX_INSTRUCTION_CHARACTERS`); and the rules a revision keeps. The
response model's schema rides in `response_format`, or in a trailing user message on the
structured-call fallback (`inference/structured.py`).

**Token effect:** measured with `inference/tokens.py`: 88 tokens of scaffolding for a
whole-document draft and 122 for a targeted one, around the document or region and the
instruction, which dominate. Targeting sends the outline and one region instead of the document,
which is what makes a small edit cost little. One call per draft, charged to the student
(`WRITER_DRAFT`), plus each followed skill's body (468 to 550 tokens) and, where a skill category
is free, one selection call before it — region A, the instruction and 276 tokens of menu, at the
internal level (`services.skills.selection_request`).

**KV cache effect:** none on the shared prefix. Region A comes first and is unchanged, and the
request is one trailing user message.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import refusal_error
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.accounts.models import Language
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import MeteredInference, request_prediction
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.services import skills as skill_library
from eulen.services.skills import Skill
from eulen.workspace import writer, writer_content
from eulen.workspace.models import (
    Document,
    DocumentEditRequest,
    EditRequestStatus,
    RevisionOrigin,
)

logger = logging.getLogger(__name__)

MAX_INSTRUCTION_CHARACTERS: Final = 2_000
"""The longest instruction one draft accepts.

Not a style rule: the instruction becomes part of a prompt whose cost is held *before* the call
is made, so an unbounded one is an unbounded hold on the student's own window."""

WHOLE_DOCUMENT_CHARACTERS: Final = 40_000
"""The most a document may hold for a *whole-document* draft to be attempted.

**Derived from what the assistant has to write, not from what it has to read.** A whole-document
draft asks the model to re-emit every block, and its answer is capped by the level it runs at: the
internal level's `inference_max_output_tokens` entry, 16,000 tokens by default. English prose is
roughly four characters a token, and a content model's JSON adds keys and braces on top of the text,
so 40,000 characters of document is already close to the whole answer. Past it the honest response
is not a longer prompt but a smaller ask — the student names the section, and the edit succeeds.
"""

STALE_AFTER: Final = timedelta(hours=1)
"""How long a `pending` edit request may sit before a retry may take it over.

A request row is written before the model call, so a process that died between the two leaves one
`pending` and its key unusable. An hour is far longer than any call this backend makes
(`inference_request_timeout_seconds` is twenty minutes) and far shorter than a student's
patience, so a retry of a genuinely abandoned request runs rather than failing for ever.
"""


class DraftRefusedError(ValueError):
    """The assistant's draft could not be used — it did not parse, or it failed the same
    validation a student's own edit would have failed."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class DraftInFlightError(ValueError):
    """Another request with this idempotency key is still being answered.

    Two requests under one key are one request, and the second is not a reason to run the model
    again — the answer to it is that the first has not finished.
    """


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
    max_content_bytes: int,
    target: writer_content.EditTarget | None = None,
    idempotency_key: str | None = None,
    skills: Sequence[Skill] = (),
) -> Document:
    """Draft one revision of a document from `instruction`, as the assistant (§16.2).

    The draft follows `skills` — the student's own choice, already checked — and, for a category
    they left free, whatever one selection call over the instruction picks (§15.6). Both are
    recorded on the request row: what was asked, and what the draft followed.

    Held before the call and charged exactly after it, through `Action.WRITER_DRAFT` and the same
    admission every other model call uses (§18.5, §20.2). `WRITER_DRAFT` rather than
    `AGENT_TASK` because the tier gate is the whole difference: `agent_tasks` is Max's alone,
    and the blueprint gives Idle prose drafting. The revision is written with
    `origin=assistant`; `generation_id` stays null because this is not a chat generation and a
    reference to one would make the column mean two different things — the *request* that caused
    this revision is `document_edit_requests`, which is where attribution belongs.

    `database` is where the hold and the request row are taken, and `session` is the caller's
    transaction, which commits the revision and the request's outcome together. They are separate
    for the reason `LibraryIndexer` separates them: the hold must commit on its own, or a charge
    could be rolled back with a failed write.

    Raises `DraftRefusedError` where the answer cannot be used (the document untouched, the
    charge released), `DraftInFlightError` where the key is already being answered, and
    `writer_content.TargetMismatchError` where the target does not address the document.
    """
    document = await writer.get_document(session, owner_user_id, document_id)
    if len(instruction) > MAX_INSTRUCTION_CHARACTERS:
        raise DraftRefusedError("the instruction is longer than a draft accepts.")
    # Every tab the document already holds is carried, as it is for a student's own edit: the
    # stored content is the starting point, not a write, so a spreadsheet stored before a write
    # rule existed can still be drafted into (`writer_content.check_sheet`).
    current = writer_content.validate(
        document.kind,
        document.content,
        diagram_max_characters=diagram_max_characters,
        unchanged=writer_content.unchanged_tabs(document.content),
    )
    if target is not None:
        writer_content.check_target(current, target)
    elif len(current.model_dump_json()) > WHOLE_DOCUMENT_CHARACTERS:
        raise DraftRefusedError(
            "this document is too large for the assistant to rewrite in one answer — name the "
            "section, slide or range you want changed."
        )

    request_row = await _reserve_request(
        database,
        owner_user_id=owner_user_id,
        document_id=document_id,
        instruction=instruction,
        target=target,
        idempotency_key=idempotency_key,
        skills=skills,
    )
    if request_row.status is EditRequestStatus.APPLIED:
        # A retry of an edit that already succeeded: the document it produced, no second call
        # and no second charge.
        return await writer.get_document(session, owner_user_id, document_id)

    levels = metered.client.levels
    selection = (
        skill_library.selection_request(
            language=language,
            content=instruction,
            levels=levels,
            output_bound=metered.credits.settings.inference_max_output_tokens_router,
        )
        if skill_library.selectable(skills)
        else None
    )
    # Held at the most skill text the draft could follow, and for the selection that would
    # choose it; the call itself is made with the skills actually chosen.
    held = _request(
        document=document,
        current=current,
        target=target,
        instruction=instruction,
        language=language,
        levels=levels,
        skills=skill_library.worst_case(skills),
    )
    now = datetime.now(UTC)
    predicted = request_prediction(metered.credits, metered.client, held, now)
    if selection is not None:
        predicted += request_prediction(metered.credits, metered.client, selection, now)
    admission = await metered.credits.reserve(
        subscription,
        action=Action.WRITER_DRAFT,
        now=now,
        hold=hold_credits(usd_of(predicted)),
    )
    if admission.reservation is None:
        # Discarded rather than refused, because a credit refusal is not a fact about the
        # *request* — it is a fact about the student's window at that moment. Recording it
        # against the key would make an edit whose window had since refilled hear the same
        # exhaustion refusal for good; the key names the ask, not the account's state. Nothing
        # was asked of the provider and nothing was charged, so there is nothing here for a
        # retry to be idempotent *about*.
        await _discard_request(database, request_row.id)
        raise refusal_error(admission)

    parser = (
        writer_content.CONTENT_MODEL[document.kind]
        if target is None
        else writer_content.region_schema(target)
    )
    try:
        async with metered.adopt(subscription, admission.reservation) as turn:
            applied = tuple(skills)
            if selection is not None:
                picked = await skill_library.select(turn, selection)
                applied = skill_library.combine(skills, skill_library.identifiers(picked))
            request = _request(
                document=document,
                current=current,
                target=target,
                instruction=instruction,
                language=language,
                levels=levels,
                skills=applied,
            )
            result = await turn.parse(request, parser)
            proposed = _proposed(current, target, result.value)
            updated = await writer.update_document(
                session,
                owner_user_id,
                document_id,
                content=proposed,
                origin=RevisionOrigin.ASSISTANT,
                diagram_max_characters=diagram_max_characters,
                max_content_bytes=max_content_bytes,
            )
            await _mark_applied(
                session,
                request_row.id,
                await writer.latest_revision_id(session, document_id),
                applied,
            )
            return updated
    except (
        writer_content.ContentValidationError,
        writer_content.TargetMismatchError,
        writer.CitationVerificationError,
        DraftRefusedError,
    ) as error:
        # Recorded where the caller's own transaction cannot roll it back: the route raises out
        # of its session, so a row written there would disappear with it.
        await _refuse_request(database, request_row.id, str(error))
        raise DraftRefusedError(str(error)) from error


def _proposed(
    current: BaseModel, target: writer_content.EditTarget | None, answer: BaseModel
) -> dict[str, Any]:
    """The content to store: the whole answer, or the answer merged into the region it named."""
    if target is None:
        return writer_content.serialise(answer)
    return writer_content.merge_region(current, target, answer)


async def _reserve_request(
    database: Database,
    *,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    instruction: str,
    target: writer_content.EditTarget | None,
    idempotency_key: str | None,
    skills: Sequence[Skill] = (),
) -> DocumentEditRequest:
    """Write the request row, or return the one the key already names.

    Committed on its own, so a concurrent request under the same key *sees* it and is told the
    first is in flight rather than starting a second model call. A row that has sat `pending`
    past `STALE_AFTER` is taken over, because the process that wrote it is not coming back.
    """
    async with database.session() as session:
        existing = await _by_key(session, owner_user_id, idempotency_key)
        if existing is not None:
            if existing.status is EditRequestStatus.APPLIED:
                # The retry of an edit that already succeeded — the caller hands back the
                # document this produced, with no second call and no second charge.
                return existing
            if _is_stale(existing):
                existing.status = EditRequestStatus.PENDING
                existing.error_reason = None
                return existing
            await _raise_for(existing)
            return existing
        row = DocumentEditRequest(
            id=uuid.uuid4(),
            user_id=owner_user_id,
            document_id=document_id,
            instruction=instruction,
            target=target.model_dump(mode="json") if target is not None else None,
            skills=skill_library.identifiers(skills),
            status=EditRequestStatus.PENDING,
            # `or None` rather than the parameter: a blank key is not a key, and storing one
            # would put every keyless edit a student asks for behind a single unique-index entry,
            # so their second edit would be answered with their first one's outcome
            # (`_by_key`'s note).
            idempotency_key=idempotency_key or None,
        )
        session.add(row)
        try:
            await session.flush()
        except IntegrityError:
            # Another request took the key between the read and the write. Re-read it and behave
            # as if it had been there all along.
            await session.rollback()
            raced = await _by_key(session, owner_user_id, idempotency_key)
            if raced is None:  # pragma: no cover — the constraint that fired was that one
                raise
            await _raise_for(raced)
            return raced
        return row


async def _by_key(
    session: AsyncSession, owner_user_id: uuid.UUID, idempotency_key: str | None
) -> DocumentEditRequest | None:
    """The request a key already names, or `None` where it names none.

    A *blank* key is no key: it is what a client sends when it builds the header from a variable
    that was never set, and `(user_id, '')` would make every keyless edit share one row — so the
    second edit a student asked for would be answered with the first one's outcome.
    """
    if not idempotency_key:
        return None
    found = await session.execute(
        select(DocumentEditRequest).where(
            DocumentEditRequest.user_id == owner_user_id,
            DocumentEditRequest.idempotency_key == idempotency_key,
        )
    )
    return found.scalars().first()


def _is_stale(row: DocumentEditRequest) -> bool:
    return (
        row.status is EditRequestStatus.PENDING and row.created_at < datetime.now(UTC) - STALE_AFTER
    )


async def _raise_for(row: DocumentEditRequest) -> None:
    """Refuse in the words the first attempt used, so a retry hears the same thing.

    Only the two *unfinished* states reach here: `applied` is handled by the caller, which has a
    document to return.
    """
    if row.status is EditRequestStatus.REFUSED:
        raise DraftRefusedError(row.error_reason or "this edit was refused.")
    raise DraftInFlightError("another request with this idempotency key is still being answered.")


async def _mark_applied(
    session: AsyncSession,
    request_id: uuid.UUID,
    revision_id: uuid.UUID | None,
    applied: Sequence[Skill] = (),
) -> None:
    """Record the outcome **in the caller's transaction**, beside the revision it names.

    An explicit `UPDATE` rather than an assignment on the object `_reserve_request` returned:
    that object was loaded in the session that reserved the key, which is closed by the time the
    answer arrives, and mutating a detached instance flushes nothing.

    Sharing the caller's transaction is the point as much as the write is — the revision and the
    record of what asked for it commit together or not at all.
    """
    await session.execute(
        update(DocumentEditRequest)
        .where(DocumentEditRequest.id == request_id)
        .values(
            status=EditRequestStatus.APPLIED,
            revision_id=revision_id,
            error_reason=None,
            applied_skills=skill_library.identifiers(applied),
        )
    )


async def _discard_request(database: Database, request_id: uuid.UUID) -> None:
    """Remove a request that never reached the provider, freeing its key.

    In its own transaction for the same reason the refusal is: the caller's session is about to
    be rolled back by the exception this runs beside, so a delete there would be undone with it.

    Deleting rather than marking is only ever right where *nothing happened* — no call, no
    charge, no content. `document_edit_requests` is the record of what was asked and answered,
    and an attempt that was never answered has no place in it.
    """
    async with database.session() as session:
        row = await session.get(DocumentEditRequest, request_id)
        if row is None:  # pragma: no cover — the row was just written
            return
        await session.delete(row)
        await session.flush()


async def _refuse_request(database: Database, request_id: uuid.UUID, reason: str) -> None:
    async with database.session() as session:
        row = await session.get(DocumentEditRequest, request_id)
        if row is None:  # pragma: no cover — the row was just written
            return
        row.status = EditRequestStatus.REFUSED
        row.error_reason = reason[:500]
        await session.flush()


def _request(
    *,
    document: Document,
    current: BaseModel,
    target: writer_content.EditTarget | None,
    instruction: str,
    language: Language,
    levels: ReasoningLevels,
    skills: Sequence[Skill] = (),
) -> InferenceRequest:
    """One structured call asking for the revised document — or for the named region (§16.2),
    behind the instructions of the skills it follows (`services.skills.fold`).

    `region_a` is the stable prefix every prose surface carries, so the assistant's identity,
    safety and diagram rules are the ones already written for it rather than a second copy that
    could drift. The schema is not restated here: `Turn.parse` appends the response model's own
    JSON schema as a trailing user message, so the shape the model is asked for and the shape this
    code validates against are the same object.
    """
    return InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(
                skill_library.fold(
                    skills, _instruction_message(document, current, target, instruction)
                )
            ),
        ),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, levels.internal, levels),
    )


def _instruction_message(
    document: Document,
    current: BaseModel,
    target: writer_content.EditTarget | None,
    instruction: str,
) -> str:
    """The student's request, with as much of the document as the edit actually needs.

    **A whole-document draft gets the document; a targeted one gets the region and the outline.**
    Sending the whole document for a targeted edit would make the target pointless — the output
    cap turns on what the assistant has to *write*, but the prompt is what the student pays to
    send, and the outline is what tells the model where this region sits without quoting the rest
    of the document back at it.
    """
    if target is None:
        return (
            f"The student is editing a Writer {document.kind.value} document titled "
            f"{document.title!r}. Its current content is below, as JSON.\n\n"
            f"```json\n{current.model_dump_json(indent=2)}\n```\n\n"
            f"Rewrite the document with this change made: {instruction}\n\n"
            "Return the complete revised document in the same JSON shape — every block, not only "
            "the ones you changed. Keep the text and citations the change does not concern, and "
            "do not invent a citation: only cite a passage that is already cited here, quoting it "
            "exactly."
        )
    lines = "\n".join(writer_content.outline(current))
    region = writer_content.region_source(current, target)
    return (
        f"The student is editing a Writer {document.kind.value} document titled "
        f"{document.title!r}, and has asked for a change to one part of it.\n\n"
        f"The document's structure, one addressed unit per line:\n\n{lines}\n\n"
        f"The part they are changing is addressed as {target.model_dump_json()} and its current "
        f"content is:\n\n```json\n{json.dumps(region, ensure_ascii=False, indent=2)}\n```\n\n"
        f"Rewrite that part with this change made: {instruction}\n\n"
        "Return only the addressed part, in the same JSON shape — the replacement, not the whole "
        "document, and nothing outside the address. Keep the text and citations the change does "
        "not concern, and do not invent a citation: only cite a passage that is already cited "
        "here, quoting it exactly."
    )


__all__ = [
    "MAX_INSTRUCTION_CHARACTERS",
    "STALE_AFTER",
    "WHOLE_DOCUMENT_CHARACTERS",
    "DraftInFlightError",
    "DraftRefusedError",
    "draft_document",
]
