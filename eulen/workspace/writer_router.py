"""§26.2's Writer routes (§16.2): the document canvas on every tier, the spreadsheet
and slide sub-editors from Mach up (§10.2 of the blueprint).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Header, Request, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import errors
from eulen.accounts.dependencies import ConsumingPrincipalDep, PrincipalDep
from eulen.accounts.entitlements import WriterAccess
from eulen.workspace import drafting, writer, writer_content
from eulen.workspace.models import Document, EditorKind, RevisionOrigin
from eulen.workspace.runtime import runtime_of
from eulen.workspace.writer_content import ContentValidationError, EditTarget

router = APIRouter(prefix="/v1", tags=["writer"])


def _require_editor_entitlement(access: WriterAccess, kind: EditorKind) -> None:
    """Idle gets the document canvas only; Mach and Escape unlock all three (§16.2)."""
    if kind is not EditorKind.DOC and access is WriterAccess.DOCUMENT:
        raise errors.not_entitled()


class DocumentResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: EditorKind
    title: str
    content: dict[str, object]
    updated_at: datetime


def _response(document: Document) -> DocumentResponse:
    return DocumentResponse(
        id=document.id,
        kind=document.kind,
        title=document.title,
        content=document.content,
        updated_at=document.updated_at,
    )


class DocumentSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: EditorKind
    title: str
    updated_at: datetime


@router.get("/documents", summary="List Writer documents")
async def list_documents(request: Request, principal: PrincipalDep) -> list[DocumentSummary]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        documents = await writer.list_documents(session, principal.user_id)
        session.expunge_all()
    return [
        DocumentSummary(id=doc.id, kind=doc.kind, title=doc.title, updated_at=doc.updated_at)
        for doc in documents
    ]


class CreateDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: EditorKind
    title: str = Field(min_length=1, max_length=300)
    content: dict[str, object]


@router.post("/documents", status_code=status.HTTP_201_CREATED, summary="Create a Writer document")
async def create_document(
    request: Request, principal: PrincipalDep, body: CreateDocumentRequest
) -> DocumentResponse:
    runtime = runtime_of(request)
    _require_editor_entitlement(principal.entitlements.capabilities.writer, body.kind)
    if len(str(body.content)) > runtime.document_content_max_bytes:
        raise errors.context_too_large()
    try:
        async with runtime.database.session() as session:
            document = await writer.create_document(
                session,
                principal.user_id,
                kind=body.kind,
                title=body.title,
                content=body.content,
                diagram_max_characters=runtime.diagram_max_characters,
            )
            session.expunge_all()
    except (ContentValidationError, writer.CitationVerificationError) as error:
        raise errors.invalid_scope(str(error)) from error
    return _response(document)


@router.get("/documents/{document_id}", summary="One Writer document")
async def read_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> DocumentResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        document = await writer.get_document(session, principal.user_id, document_id)
        session.expunge_all()
    return _response(document)


class UpdateDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=300)
    content: dict[str, object] | None = None


@router.patch("/documents/{document_id}", summary="Edit a Writer document")
async def update_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID, body: UpdateDocumentRequest
) -> DocumentResponse:
    """The same gates `POST` applies, applied to an edit too: the size bound, which a
    `PATCH` could otherwise walk straight past, and the editor's tier — a spreadsheet or deck
    on an account that has since dropped to Idle is dormant (§10.8), readable and exportable
    but not editable until the student is back on a tier that includes it."""
    runtime = runtime_of(request)
    if body.content is not None and len(str(body.content)) > runtime.document_content_max_bytes:
        raise errors.context_too_large()
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            document = await writer.update_document(
                session,
                principal.user_id,
                document_id,
                title=body.title,
                content=body.content,
                origin=RevisionOrigin.USER,
                diagram_max_characters=runtime.diagram_max_characters,
            )
            session.expunge_all()
    except (ContentValidationError, writer.CitationVerificationError) as error:
        raise errors.invalid_scope(str(error)) from error
    return _response(document)


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a Writer document",
)
async def delete_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> None:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        await writer.delete_document(session, principal.user_id, document_id)


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1, max_length=drafting.MAX_INSTRUCTION_CHARACTERS)
    target: EditTarget | None = None
    """Which part of the document to change, or null to rewrite the whole thing (§16.2).

    A block of a `doc`, a slide of a deck, or an `A1:C10` rectangle of a tab. Naming one keeps
    the answer inside the model's output cap and makes the resulting revision a legible change;
    omitting it is a whole-document draft, which is refused for a document too large to re-emit
    in one answer (`drafting.WHOLE_DOCUMENT_CHARACTERS`)."""


@router.post(
    "/documents/{document_id}/drafts",
    summary="Ask Eulen to draft a change into a document",
)
async def draft_into_document(
    request: Request,
    principal: ConsumingPrincipalDep,
    document_id: uuid.UUID,
    body: DraftRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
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
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            document = await drafting.draft_document(
                runtime.database,
                session,
                metered=runtime.metered,
                subscription=principal.entitlements.subscription,
                owner_user_id=principal.user_id,
                document_id=document_id,
                instruction=body.instruction,
                language=principal.user.preferred_language,
                diagram_max_characters=runtime.diagram_max_characters,
                target=body.target,
                idempotency_key=idempotency_key,
            )
            session.expunge_all()
    except drafting.DraftInFlightError as error:
        raise errors.too_many_actions() from error
    except (
        ContentValidationError,
        writer.CitationVerificationError,
        writer_content.TargetMismatchError,
    ) as error:
        raise errors.invalid_scope(str(error)) from error
    except drafting.DraftRefusedError as error:
        # The assistant's answer could not be used — it did not parse, or it failed the same
        # validation a student's own edit would. The document is untouched, the charge released,
        # and the refusal names the reason because the student can act on it.
        raise errors.invalid_scope(error.reason) from error
    return _response(document)


class RevisionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    origin: RevisionOrigin
    created_at: datetime


@router.get("/documents/{document_id}/revisions", summary="A document's revision history")
async def list_revisions(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> list[RevisionResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        revisions = await writer.list_revisions(session, principal.user_id, document_id)
        session.expunge_all()
    return [
        RevisionResponse(id=revision.id, origin=revision.origin, created_at=revision.created_at)
        for revision in revisions
    ]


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
        # A revision stored before a rule it now fails is refused as the edit it would be,
        # never served back unchecked — a diagram written before diagrams were validated, or
        # a citation written before every citation was verified. Both are the honest answer
        # to a revert that would put unverified content into a handed-in document, and both
        # are a request the student can act on rather than a 500.
        raise errors.invalid_scope(str(error)) from error
    return _response(document)


__all__ = ["router"]
