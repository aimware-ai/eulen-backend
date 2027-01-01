"""§26.2's Writer routes (§16.2): the document canvas on every tier, the spreadsheet
and slide sub-editors from Plus up (§10.2 of the blueprint).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Header, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from eulen.accounts import catalogue, errors
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    IdempotencyKey,
    PrincipalBeforeConsentDep,
    PrincipalDep,
)
from eulen.accounts.entitlements import WriterAccess
from eulen.accounts.models import Language
from eulen.data.engine import Database
from eulen.inference.audience import audience_of
from eulen.services import pagination
from eulen.services import skills as skill_library
from eulen.services.skills import SkillChoice
from eulen.workspace import (
    citation_styles,
    drafting,
    feedback,
    library,
    writer,
    writer_content,
)
from eulen.workspace.models import (
    Document,
    DocumentEditRequest,
    DocumentFeedback,
    EditorKind,
    EditRequestStatus,
    RevisionOrigin,
)
from eulen.workspace.runtime import runtime_of
from eulen.workspace.writer_content import (
    ContentTooLargeError,
    ContentValidationError,
    EditTarget,
)
from eulen.workspace.writer_sources import MAX_SOURCES

MAX_QUERY_CHARACTERS: Final = 200
"""The longest search of the documents, as of the Library."""

router = APIRouter(prefix="/v1", tags=["writer"])


def _require_editor_entitlement(access: WriterAccess, kind: EditorKind) -> None:
    """Idle gets the document canvas only; Plus, Pro and Max unlock all three (§16.2)."""
    if kind is not EditorKind.DOC and access is WriterAccess.DOCUMENT:
        raise errors.not_entitled()


def _expected_version(if_match: str | None) -> int | None:
    """The version an `If-Match` header names, or `None` where the client sent none.

    `If-Match` carries an ETag; this API's ETags are the document's own integer version, sent
    bare or quoted. A header that is not an integer is a client mistake the request model
    cannot catch, so it is refused rather than ignored — silently dropping it would turn the
    concurrency check the client believes it has into one it does not.
    """
    if if_match is None or if_match.strip() in ("", "*"):
        return None
    try:
        return int(if_match.strip().strip('"'))
    except ValueError as error:
        raise errors.invalid_scope(
            f"the If-Match header {if_match!r} is not a document version"
        ) from error


class DocumentResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: EditorKind
    title: str
    content: dict[str, object]
    version: int
    """The optimistic-concurrency version, sent back on the next save as `If-Match`."""
    updated_at: datetime
    course_id: uuid.UUID | None
    """The course it is filed under, or null."""
    retracted_sources: list[uuid.UUID]
    """The sources `content` cites that are, or are headed by, papers known at this read to have
    been retracted (§32.166, §32.167), each by the id the content cites it by: a citation's
    `chunk_id` or a `reference`.
    Nothing is said of a source that is not here."""


async def _response(database: Database, document: Document) -> DocumentResponse:
    return DocumentResponse(
        id=document.id,
        kind=document.kind,
        title=document.title,
        content=document.content,
        version=document.version,
        updated_at=document.updated_at,
        course_id=document.course_id,
        retracted_sources=await writer.retracted_sources(database, document.kind, document.content),
    )


class DocumentSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: EditorKind
    title: str
    updated_at: datetime
    course_id: uuid.UUID | None


def _summary(document: Document) -> DocumentSummary:
    return DocumentSummary(
        id=document.id,
        kind=document.kind,
        title=document.title,
        updated_at=document.updated_at,
        course_id=document.course_id,
    )


@router.get("/documents", summary="List Writer documents")
async def list_documents(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    query: Annotated[str | None, Query(max_length=MAX_QUERY_CHARACTERS)] = None,
    course_id: uuid.UUID | None = None,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[DocumentSummary]:
    """A page of documents, most recently edited first. The next page, if there is one, is
    announced on the `Link` and `X-Next-Cursor` headers (`services/pagination.py`).

    `query` keeps documents whose title or words contain it, ignoring case; `course_id` those
    filed under that course. Both narrow together."""
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        page = await writer.list_documents(
            session,
            principal.user_id,
            query=query,
            course_id=course_id,
            limit=limit,
            cursor=position,
        )
        session.expunge_all()
    pagination.announce(request, response, page.next)
    return [_summary(document) for document in page.items]


class RemovedDocument(DocumentSummary):
    deleted_at: datetime


@router.get("/documents/removed", summary="Documents that were deleted and can be restored")
async def list_removed_documents(
    request: Request, principal: PrincipalDep
) -> list[RemovedDocument]:
    """The last deleted first, at most 100. `POST /documents/{id}/restore` brings one back."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        return [
            RemovedDocument(**_summary(document).model_dump(), deleted_at=document.deleted_at)
            for document in await writer.removed_documents(session, principal.user_id)
            if document.deleted_at is not None
        ]


DocumentTitle = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=writer.TITLE_MAX_CHARACTERS),
]
"""What a document is called: trimmed, so one of nothing but spaces is refused."""


class CreateDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: EditorKind
    title: DocumentTitle
    content: dict[str, object]
    course_id: uuid.UUID | None = None
    """The course to file it under."""


@router.post("/documents", status_code=status.HTTP_201_CREATED, summary="Create a Writer document")
async def create_document(
    request: Request, principal: PrincipalDep, body: CreateDocumentRequest
) -> DocumentResponse:
    runtime = runtime_of(request)
    _require_editor_entitlement(principal.entitlements.capabilities.writer, body.kind)
    try:
        async with runtime.database.session() as session:
            await catalogue.known_course(session, body.course_id, principal.user)
            document = await writer.create_document(
                session,
                principal.user_id,
                kind=body.kind,
                title=body.title,
                content=body.content,
                diagram_max_characters=runtime.diagram_max_characters,
                max_content_bytes=runtime.document_content_max_bytes,
                course_id=body.course_id,
            )
            session.expunge_all()
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    except (ContentValidationError, writer.CitationVerificationError) as error:
        raise errors.invalid_scope(str(error)) from error
    return await _response(runtime.database, document)


class CopyDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: DocumentTitle


@router.post(
    "/documents/{document_id}/copy",
    status_code=status.HTTP_201_CREATED,
    summary="Copy a Writer document",
)
async def copy_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID, body: CopyDocumentRequest
) -> DocumentResponse:
    """A second document with the same content, course and citations, and a history of its own.
    Gated by tier as creating one is."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            original = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, original.kind)
            document = await writer.copy_document(
                session,
                principal.user_id,
                document_id,
                title=body.title,
                diagram_max_characters=runtime.diagram_max_characters,
                max_content_bytes=runtime.document_content_max_bytes,
            )
            session.expunge_all()
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    except ContentValidationError as error:
        raise errors.invalid_scope(str(error)) from error
    return await _response(runtime.database, document)


class SaveAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: uuid.UUID


@router.post(
    "/documents/from-message",
    status_code=status.HTTP_201_CREATED,
    summary="Keep an answer as a Writer document",
)
async def save_answer(
    request: Request, principal: PrincipalDep, body: SaveAnswerRequest
) -> DocumentResponse:
    """One of Eulen's answers as a new document, with its headings, lists, diagrams and verified
    citations. Every plan has the document editor, and nothing is generated, so nothing is
    charged. `404` for a message that is not an answer this student may read."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            document = await writer.document_from_answer(
                session,
                principal.user,
                body.message_id,
                entitled=principal.entitlements.capabilities.study_group_membership,
                diagram_max_characters=runtime.diagram_max_characters,
                max_content_bytes=runtime.document_content_max_bytes,
            )
            session.expunge_all()
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    except ContentValidationError as error:
        raise errors.invalid_scope(str(error)) from error
    return await _response(runtime.database, document)


@router.get("/documents/{document_id}", summary="One Writer document")
async def read_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> DocumentResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        document = await writer.get_document(session, principal.user_id, document_id)
        session.expunge_all()
    return await _response(runtime.database, document)


class UpdateDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: DocumentTitle | None = None
    content: dict[str, object] | None = None
    course_id: uuid.UUID | None = None
    """The course to file it under; null, sent, files it under none. Left out, it stays."""


@router.patch("/documents/{document_id}", summary="Edit a Writer document")
async def update_document(
    request: Request,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    body: UpdateDocumentRequest,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> DocumentResponse:
    """The same gates `POST` applies, applied to an edit too: the size bound, which a
    `PATCH` could otherwise walk straight past, and the editor's tier — a spreadsheet or deck
    on an account that has since dropped to Idle is dormant (§10.8), readable and exportable
    but not editable until the student is back on a tier that includes it.

    **`If-Match` is the optimistic-concurrency check** (§16.2): the version read from the
    document's last response, sent back on the save. A version the document has moved past is
    a `409` the client recovers from by reloading, rather than a silent overwrite of whatever
    the other device wrote.
    """
    runtime = runtime_of(request)
    expected_version = _expected_version(if_match)
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            # Filing a document under a course is not editing it: a dormant one can still be filed.
            if body.title is not None or body.content is not None:
                _require_editor_entitlement(
                    principal.entitlements.capabilities.writer, existing.kind
                )
            await catalogue.known_course(session, body.course_id, principal.user)
            document = await writer.update_document(
                session,
                principal.user_id,
                document_id,
                title=body.title,
                content=body.content,
                course_id=body.course_id
                if "course_id" in body.model_fields_set
                else writer.UNCHANGED,
                origin=RevisionOrigin.USER,
                diagram_max_characters=runtime.diagram_max_characters,
                max_content_bytes=runtime.document_content_max_bytes,
                expected_version=expected_version,
            )
            session.expunge_all()
    except writer.VersionConflictError as error:
        raise errors.version_conflict() from error
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    except (ContentValidationError, writer.CitationVerificationError) as error:
        raise errors.invalid_scope(str(error)) from error
    return await _response(runtime.database, document)


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a Writer document",
)
async def delete_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> None:
    """Hide the document (§4.6). It is kept, and `POST …/restore` brings it back."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        await writer.delete_document(session, principal.user_id, document_id)


@router.post("/documents/{document_id}/restore", summary="Restore a deleted Writer document")
async def restore_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> DocumentResponse:
    """Undo a delete: the document, its content, version and history, exactly as they were.

    Nothing purges a deleted document (user content is kept indefinitely, `AIMWARE_CONCEPT.md`
    §4.17), so an undo works for as long as the student has the id. A document that is not
    deleted answers `200` with itself, so a retried undo is answered rather than refused; one that
    is not this student's, or never existed, is `not_found`. Not gated by tier: a dormant sheet or
    deck comes back as readable as it was before it was deleted (§10.8).
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        document = await writer.restore_document(session, principal.user_id, document_id)
        session.expunge_all()
    return await _response(runtime.database, document)


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instruction: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=drafting.MAX_INSTRUCTION_CHARACTERS
        ),
    ]
    target: EditTarget | None = None
    """Which part of the document to change, or null to rewrite the whole thing (§16.2).

    A block of a `doc`, a slide of a deck, or an `A1:C10` rectangle of a tab. Naming one keeps
    the answer inside the model's output cap and makes the resulting revision a legible change;
    omitting it is a whole-document draft, which is refused for a document too large to re-emit
    in one answer (`drafting.WHOLE_DOCUMENT_CHARACTERS`)."""

    skills: SkillChoice = ()
    """Eulen's skills for this draft, by identifier, at most one per category (§15.6) — a
    citation style the draft's references are to follow, for instance. Eulen may add one for a
    category left free from what the instruction asks for."""

    source_ids: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_SOURCES)
    """Library items to write from. What the draft takes from them it cites."""


@router.post(
    "/documents/{document_id}/drafts",
    summary="Ask Eulen to draft a change into a document",
)
async def draft_into_document(
    request: Request,
    principal: ConsumingPrincipalDep,
    document_id: uuid.UUID,
    body: DraftRequest,
    idempotency_key: IdempotencyKey = None,
) -> DocumentResponse:
    """§16.2's drafting: the assistant edits the document, as one more revision.

    **Gated exactly as editing is.** The editor's tier is checked first, so a spreadsheet or
    deck on an account that has dropped to Idle is refused here for the same reason `PATCH`
    refuses it — a draft is an edit (§10.8). And the principal must be able to consume credits,
    because this is a model call: an account that may not spend does not get one.

    **The result is a revision, not a message.** It carries `origin=assistant`, so it appears in
    the same history a student's own edits do, and reverting is the same revert — which is what
    makes §16.2's "attributable and reversible" true of an assistant's draft and a student's edit
    alike. What was *asked for* is recorded beside it (`document_edit_requests`), because a
    revision says what changed and never why.

    **`Idempotency-Key` makes a retry free.** Answering costs a model call, so a retry after a
    dropped connection must not buy a second one; with a key the retry is handed the revision the
    first attempt wrote. A key still being answered is `too_many_actions` — two requests under one
    key are one request, and a running action is exactly what that answer already means (§18.5).
    A key that already names another request — a proposal, or an ask about another document — is
    `invalid_scope` with `details.code` `idempotency_key_reused`.

    **Written against the version it was asked of.** A document the student saved while Eulen was
    answering refuses the draft (`invalid_scope`, uncharged) rather than having their save
    overwritten. A client that wants the student to review the change before it lands asks for a
    proposal instead (`POST …/proposals`).
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            audience = await audience_of(session, principal.user)
        document = await drafting.draft_document(
            runtime.database,
            metered=runtime.metered,
            subscription=principal.entitlements.subscription,
            owner_user_id=principal.user_id,
            document_id=document_id,
            instruction=body.instruction,
            language=principal.user.preferred_language,
            audience=audience,
            diagram_max_characters=runtime.diagram_max_characters,
            max_content_bytes=runtime.document_content_max_bytes,
            target=body.target,
            idempotency_key=idempotency_key,
            skills=skill_library.checked(body.skills),
            sources=await drafting.sources_of(
                runtime.database,
                principal.user_id,
                body.source_ids,
                knowledge=runtime.knowledge,
                embed=runtime.embed,
            ),
        )
    except drafting.DraftInFlightError as error:
        raise errors.too_many_actions() from error
    except drafting.EditRequestRefusedError as error:
        raise errors.invalid_scope(error.reason, code=error.code.value) from error
    except (
        ContentValidationError,
        writer.CitationVerificationError,
        writer_content.TargetMismatchError,
    ) as error:
        raise errors.invalid_scope(str(error)) from error
    except drafting.DraftRefusedError as error:
        # Nothing to draft from, or an answer that failed the validation a student's own edit
        # would. The document is untouched, any charge released, and the refusal names the reason
        # because the student can act on it.
        raise errors.invalid_scope(error.reason) from error
    return await _response(runtime.database, document)


ProposalStatus = Literal["proposed", "applied", "discarded"]
"""Where a proposal stands: waiting for the student, accepted into the document, or declined."""

_PROPOSAL_STATUS: dict[EditRequestStatus, ProposalStatus] = {
    EditRequestStatus.PROPOSED: "proposed",
    EditRequestStatus.APPLIED: "applied",
    EditRequestStatus.DISCARDED: "discarded",
}


class DraftProposalResponse(BaseModel):
    """One of Eulen's proposed changes to a document, for the student to review (§16.2)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    """The proposal's id — what `…/accept` and `…/discard` name."""
    document_id: uuid.UUID
    status: ProposalStatus
    instruction: str
    """What the student asked for, as they wrote it."""
    target: dict[str, object] | None
    """The part of the document the ask was scoped to, as the request carried it, or null for the
    whole document."""
    base_version: int
    """The document version the proposal was made against. Only a document still at this version
    accepts it; one that has moved on answers `version_conflict`."""
    content: dict[str, object]
    """The whole content the document would hold once the proposal is accepted — the document at
    `base_version` with Eulen's change made — in the document's own shape."""
    applied_skills: list[str]
    """The skills the proposal followed (§15.6): the student's, then any Eulen picked."""
    created_at: datetime


def _proposal_response(row: DocumentEditRequest) -> DraftProposalResponse:
    base_version = row.base_version
    content = row.proposed_content
    # `drafting` hands back only an answered proposal, which carries both.
    assert base_version is not None and content is not None
    return DraftProposalResponse(
        id=row.id,
        document_id=row.document_id,
        status=_PROPOSAL_STATUS[row.status],
        instruction=row.instruction,
        target=row.target,
        base_version=base_version,
        content=content,
        applied_skills=list(row.applied_skills or ()),
        created_at=row.created_at,
    )


@router.post(
    "/documents/{document_id}/proposals",
    status_code=status.HTTP_201_CREATED,
    summary="Ask Eulen to propose a change to a document, for the student to review",
)
async def propose_change(
    request: Request,
    principal: ConsumingPrincipalDep,
    document_id: uuid.UUID,
    body: DraftRequest,
    idempotency_key: IdempotencyKey = None,
) -> DraftProposalResponse:
    """§16.2's drafting, as a proposal: Eulen's change, returned for review and **not** written.

    The same request as `POST …/drafts`, gated, held, charged and refused exactly as a draft is —
    the editor's tier, a principal that may spend, one `writer_draft` charge for the model call
    (charged now, because the call is the cost), and every check the write would make, including
    citations against the corpus. What differs is the outcome: the document, its version and its
    history are unchanged, and the answer is the proposal — the whole content the document would
    hold, and the version it was made against. The student accepts it (`…/accept`), in whole or in
    part, or discards it (`…/discard`).

    A sibling route rather than a flag on `…/drafts`, so each route has one response type: a
    client reading a `DocumentResponse` never has to ask whether it was written.

    **`Idempotency-Key`** works as on `…/drafts`: a retry is handed the same proposal — in whatever
    state it has reached — with no second call and no second charge; a key still being answered is
    `too_many_actions`; one naming another request is `invalid_scope` (`idempotency_key_reused`).
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            audience = await audience_of(session, principal.user)
        proposal = await drafting.propose_document(
            runtime.database,
            metered=runtime.metered,
            subscription=principal.entitlements.subscription,
            owner_user_id=principal.user_id,
            document_id=document_id,
            instruction=body.instruction,
            language=principal.user.preferred_language,
            audience=audience,
            diagram_max_characters=runtime.diagram_max_characters,
            max_content_bytes=runtime.document_content_max_bytes,
            target=body.target,
            idempotency_key=idempotency_key,
            skills=skill_library.checked(body.skills),
            sources=await drafting.sources_of(
                runtime.database,
                principal.user_id,
                body.source_ids,
                knowledge=runtime.knowledge,
                embed=runtime.embed,
            ),
        )
    except drafting.DraftInFlightError as error:
        raise errors.too_many_actions() from error
    except drafting.EditRequestRefusedError as error:
        raise errors.invalid_scope(error.reason, code=error.code.value) from error
    except (ContentValidationError, writer_content.TargetMismatchError) as error:
        raise errors.invalid_scope(str(error)) from error
    except drafting.DraftRefusedError as error:
        # As for a draft: the answer could not be used, nothing was kept, the charge released.
        raise errors.invalid_scope(error.reason) from error
    return _proposal_response(proposal)


@router.get(
    "/documents/{document_id}/proposals",
    summary="A document's proposals waiting for review",
)
async def list_proposals(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> list[DraftProposalResponse]:
    """The proposals still waiting for the student, newest first — what restores a review that a
    reload interrupted.

    Only `proposed` ones, at most `drafting.OPEN_PROPOSALS_LIMIT` (20); one accepted or discarded
    is no longer waiting. A proposal whose `base_version` is behind the document's `version` is
    listed too: it can no longer be accepted, and the client offers to discard it or ask again.
    A deleted document has none to list, and is `not_found`.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        rows = await drafting.open_proposals(session, principal.user_id, document_id)
        return [_proposal_response(row) for row in rows]


class AcceptProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: dict[str, object] | None = None
    """The content to write, where the student accepted only some of the changes; null or absent
    to accept the proposal whole.

    In the document's own shape, and made only of units — a document's blocks, a deck's slides, a
    spreadsheet's cells — that the document holds now or the proposal holds, in any order and with
    any left out. Anything else is `invalid_scope` (`content_not_proposed`): what is written under
    Eulen's name is what Eulen proposed or what the student had already saved."""


@router.post(
    "/documents/{document_id}/proposals/{proposal_id}/accept",
    summary="Accept a proposal into its document",
)
async def accept_proposal(
    request: Request,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    proposal_id: uuid.UUID,
    body: AcceptProposalRequest | None = None,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> DocumentResponse:
    """Write a proposal — whole, or the part the student accepted — as one revision with
    `origin=assistant`, and mark it `applied` in the same transaction (§16.2).

    Gated as `PATCH` is: a spreadsheet or deck on an account that has dropped to Idle is dormant
    (§10.8) and refuses it. Nothing is charged; the proposal's call was charged when it was made.

    **Only into the document it was made against.** A document whose version is no longer the
    proposal's `base_version` — or not the `If-Match` version, where one is sent — answers `409
    version_conflict`, and nothing is written: the client offers to discard the proposal or ask
    again. The write itself is `PATCH`'s, with its size bound (`context_too_large`), its gate and
    its citation checks (`invalid_scope`).

    **Idempotent.** Accepting an accepted proposal answers with the document as it is; a discarded
    one is `invalid_scope` (`proposal_discarded`). A proposal that is not this student's, not this
    document's, or not a proposal is `not_found`.
    """
    runtime = runtime_of(request)
    expected_version = _expected_version(if_match)
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            document = await drafting.accept_proposal(
                session,
                owner_user_id=principal.user_id,
                document_id=document_id,
                proposal_id=proposal_id,
                expected_version=expected_version,
                content=body.content if body is not None else None,
                diagram_max_characters=runtime.diagram_max_characters,
                max_content_bytes=runtime.document_content_max_bytes,
            )
            session.expunge_all()
    except writer.VersionConflictError as error:
        raise errors.version_conflict() from error
    except drafting.EditRequestRefusedError as error:
        raise errors.invalid_scope(error.reason, code=error.code.value) from error
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    except (ContentValidationError, writer.CitationVerificationError) as error:
        raise errors.invalid_scope(str(error)) from error
    return await _response(runtime.database, document)


@router.post(
    "/documents/{document_id}/proposals/{proposal_id}/discard",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Discard a proposal",
)
async def discard_proposal(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID, proposal_id: uuid.UUID
) -> None:
    """Decline a proposal: it is marked `discarded`, and the document is untouched.

    Idempotent: a discarded proposal answers `204` again. An accepted one is `invalid_scope`
    (`proposal_applied`) — its change is in the document, and undoing it is a revert of the
    revision it wrote. Not gated by tier: declining a change writes nothing.
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            await drafting.discard_proposal(
                session,
                owner_user_id=principal.user_id,
                document_id=document_id,
                proposal_id=proposal_id,
            )
    except drafting.EditRequestRefusedError as error:
        raise errors.invalid_scope(error.reason, code=error.code.value) from error


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions: str | None = Field(default=None, max_length=feedback.MAX_INSTRUCTIONS_CHARACTERS)
    """The assignment's instructions or rubric, as the student has them."""
    rubric_item_id: uuid.UUID | None = None
    """A Library item holding the rubric."""


class FeedbackResponse(feedback.Feedback):
    """What Eulen said about one version of a document (§16.2)."""

    id: uuid.UUID
    document_id: uuid.UUID
    version: int
    """The document's version it read."""
    revision_id: uuid.UUID | None
    """The revision that holds that version."""
    instructions: str | None
    rubric_item_id: uuid.UUID | None
    rubric_title: str | None
    compared_with_id: uuid.UUID | None
    """The earlier feedback its `earlier_level`s and `progress` are measured against, or null."""
    created_at: datetime


def _feedback_response(row: DocumentFeedback) -> FeedbackResponse:
    said = feedback.result_of(row)
    return FeedbackResponse(
        summary=said.summary,
        criteria=said.criteria,
        id=row.id,
        document_id=row.document_id,
        version=row.version,
        revision_id=row.revision_id,
        instructions=row.instructions,
        rubric_item_id=row.rubric_item_id,
        rubric_title=row.rubric_title,
        compared_with_id=row.compared_with_id,
        created_at=row.created_at,
    )


@router.post(
    "/documents/{document_id}/feedback",
    status_code=status.HTTP_201_CREATED,
    summary="Ask Eulen for feedback on a document",
)
async def give_feedback(
    request: Request,
    principal: ConsumingPrincipalDep,
    document_id: uuid.UUID,
    body: FeedbackRequest,
    idempotency_key: IdempotencyKey = None,
) -> FeedbackResponse:
    """What the document does well and what to change, criterion by criterion (§16.2).

    **The document is not changed**: no revision, no proposal, no new version. Every quotation is
    the document's own words. A level is guidance, not a mark. It is written in the person's
    display language, whatever language the document is in.

    A document, a spreadsheet or a deck. Feedback asked again with the same instructions and
    rubric, of a later version, is compared with the last in the same language: each criterion
    carries the level it had and what changed.

    One `writer_draft` charge. A retry under the same `Idempotency-Key` is handed the same
    feedback; one still being written is `too_many_actions`. A document longer than one reading
    takes is `context_too_large`, and one with no words is `invalid_scope`.
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            audience = await audience_of(session, principal.user)
        row = await feedback.give(
            runtime.database,
            metered=runtime.metered,
            subscription=principal.entitlements.subscription,
            owner_user_id=principal.user_id,
            document_id=document_id,
            instructions=body.instructions,
            rubric_item_id=body.rubric_item_id,
            language=principal.user.preferred_language,
            audience=audience,
            idempotency_key=idempotency_key,
        )
    except drafting.DraftInFlightError as error:
        raise errors.too_many_actions() from error
    except feedback.FeedbackTooLongError as error:
        raise errors.context_too_large() from error
    except feedback.FeedbackRefusedError as error:
        raise errors.invalid_scope(error.reason) from error
    return _feedback_response(row)


@router.get("/documents/{document_id}/feedback", summary="The feedback given on a document")
async def list_feedback(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> list[FeedbackResponse]:
    """The newest first, at most 50, each naming the version it read."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        rows = await feedback.listed(session, principal.user_id, document_id)
        return [_feedback_response(row) for row in rows]


class CitationsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_ids: list[uuid.UUID] = Field(min_length=1, max_length=citation_styles.MAX_REFERENCES)
    style: citation_styles.CitationStyle
    language: Language
    """The language of the text they are cited in, which orders the list."""


class CitationText(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    italic: bool


class WrittenCitation(BaseModel):
    """One Library item, cited."""

    model_config = ConfigDict(frozen=True)

    item_id: uuid.UUID
    entry: list[CitationText]
    """Its line in the list of references."""
    in_text: list[CitationText]
    """What stands in the sentence that cites it."""
    number: int | None
    """Its number, in a style that numbers them."""
    language: Language
    """The language the entry is written in: its title's own."""


class CitationsResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    citations: list[WrittenCitation]
    """In the order the style lists them."""


@router.post("/references/citations", summary="Cite Library items in a style")
async def write_citations(
    request: Request, principal: PrincipalBeforeConsentDep, body: CitationsRequest
) -> CitationsResponse:
    """Each item as its entry in the list of references and as it is cited in a sentence.

    Formatted by rule from what the Library holds about each item, never written by a model, so
    nothing is charged. A numbered style numbers them in the order they were sent. An item that is
    not in this student's Library is left out of the answer: a document may cite one that was
    since removed, and keeps what was written of it.

    It only reads, so it needs no consent, like every other way to read one's work (§5.7)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        sources = await library.references(session, principal.user_id, body.item_ids)
    written = await asyncio.to_thread(
        citation_styles.write, sources, body.style, language=body.language
    )
    return CitationsResponse(
        citations=[
            WrittenCitation(
                item_id=uuid.UUID(one.key),
                entry=[CitationText(text=span.text, italic=span.italic) for span in one.entry],
                in_text=[CitationText(text=span.text, italic=span.italic) for span in one.in_text],
                number=one.number,
                language=one.language,
            )
            for one in written
        ]
    )


class RevisionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    origin: RevisionOrigin
    created_at: datetime
    sequence: int
    """The revision's place in the document's history — the document's `version` when it was
    written. Higher is newer."""
    instruction: str | None
    """For a revision Eulen wrote, what the student asked for, in their own words; null for the
    student's own edit and for a revert."""
    restored_from: uuid.UUID | None
    """For a revert, the revision whose content it restored; null otherwise, and for a revert
    written before this was recorded."""


def _revision_response(entry: writer.RevisionEntry) -> RevisionResponse:
    revision = entry.revision
    return RevisionResponse(
        id=revision.id,
        origin=revision.origin,
        created_at=revision.created_at,
        sequence=revision.sequence,
        instruction=entry.instruction,
        restored_from=revision.restored_from_revision_id,
    )


@router.get("/documents/{document_id}/revisions", summary="A document's revision history")
async def list_revisions(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[RevisionResponse]:
    """A page of the history, newest first by `sequence`. The next page, if there is one, is
    announced on the `Link` and `X-Next-Cursor` headers (`services/pagination.py`); the cursor is
    this list's own, and one from another list is refused (`422`)."""
    position = pagination.parse_sequence(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        page = await writer.list_revisions(
            session, principal.user_id, document_id, limit=limit, cursor=position
        )
        session.expunge_all()
    pagination.announce(request, response, page.next)
    return [_revision_response(entry) for entry in page.items]


@router.post(
    "/documents/{document_id}/revisions/{revision_id}/revert",
    summary="Revert to an earlier revision",
)
async def revert_document(
    request: Request,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    revision_id: uuid.UUID,
) -> DocumentResponse:
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            document = await writer.revert_to(
                session,
                principal.user_id,
                document_id,
                revision_id,
                diagram_max_characters=runtime.diagram_max_characters,
            )
            session.expunge_all()
    except (ContentValidationError, writer.CitationVerificationError) as error:
        # A revision stored before a rule it now fails — a diagram written before diagrams
        # were validated, a list citation nothing verified — is refused as the edit it would
        # be, never served back unchecked.
        raise errors.invalid_scope(str(error)) from error
    return await _response(runtime.database, document)


class RevisionDetail(RevisionResponse):
    content: dict[str, object]


@router.get(
    "/documents/{document_id}/revisions/{revision_id}",
    summary="One revision's content",
)
async def read_revision(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID, revision_id: uuid.UUID
) -> RevisionDetail:
    """One revision in full — what a client inspects a state with before reverting to it
    (§16.2), rather than only the id and origin the list gives."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        entry = await writer.get_revision(session, principal.user_id, document_id, revision_id)
        session.expunge_all()
    return RevisionDetail(**_revision_response(entry).model_dump(), content=entry.revision.content)


class RevisionDiff(BaseModel):
    model_config = ConfigDict(frozen=True)

    diff: str


@router.get(
    "/documents/{document_id}/revisions/{revision_id}/diff",
    summary="A unified diff between two revisions",
)
async def read_revision_diff(
    request: Request,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    revision_id: uuid.UUID,
    against: Annotated[uuid.UUID, Query()],
) -> RevisionDiff:
    """The text that changed between two revisions (§16.2).

    `against` names the revision to compare with — usually the one that preceded
    `revision_id`, but either order works. The same diff answers "what changed in this edit"
    and "what did this revert actually do", because a revert is a revision like any other. Two
    that are too long to compare are `context_too_large`.
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            text = await writer.diff(session, principal.user_id, document_id, revision_id, against)
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    return RevisionDiff(diff=text)


__all__ = ["router"]
