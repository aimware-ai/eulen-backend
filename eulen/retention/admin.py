"""The administrative surface's announcement operations: publish, list, withdraw (D28).

Joins the machine-only surface `billing.admin` opened (§19.6) rather than inventing a second one:
outside `/v1` and the published schema, signed with the operator secret over the whole request
(`security.signed_requests`), refused outright where `ADMIN_API_SECRET` is absent, and every change
names the operator and the evidence they acted on. An announcement is shown to every account, so
publishing one is an operator's act and never a student's route.

**No edit.** A published notice's words never change under its id (`retention.models`): to correct
or replace one, withdraw it and publish the new words, which every account then sees — including
those who closed the old one, because it is a different notice.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.retention import announcements
from eulen.retention.models import Announcement
from eulen.retention.runtime import runtime_of
from eulen.security.signed_requests import operator_signature

router = APIRouter(prefix="/internal/v1/admin", tags=["internal"], include_in_schema=False)

Operator = Annotated[str, Field(min_length=1, max_length=200)]
"""Who is acting, as the operator's tooling names them; the signature is what attests it."""

Evidence = Annotated[str, Field(min_length=1, max_length=2000)]
"""What the operator relied on: the decision or ticket the act answers."""

Title = Annotated[str, Field(min_length=1, max_length=120)]
"""A card's title: one short line in a sidebar footer (`components/Announcement.md`)."""

Body = Annotated[str, Field(min_length=1, max_length=300)]
"""The card's description: "one or two lines of supporting words"."""


class PublishRequest(BaseModel):
    """Publish an announcement to every account, in both languages."""

    model_config = ConfigDict(extra="forbid")

    title_en: Title
    title_ar: Title
    body_en: Body | None = None
    body_ar: Body | None = None
    """Both or neither."""

    operator: Operator
    evidence: Evidence


class WithdrawRequest(BaseModel):
    """Stop showing an announcement."""

    model_config = ConfigDict(extra="forbid")

    operator: Operator
    evidence: Evidence


class OperatorAnnouncementResponse(BaseModel):
    """An announcement as an operator reads it: both languages, and its whole record."""

    model_config = ConfigDict(frozen=True)

    announcement_id: uuid.UUID
    title_en: str
    title_ar: str
    body_en: str | None
    body_ar: str | None
    published_at: datetime
    published_by: str
    publication_evidence: str
    withdrawn_at: datetime | None
    withdrawn_by: str | None
    withdrawal_evidence: str | None


class WithdrawalResponse(BaseModel):
    """What a withdrawal did, and the announcement as it now stands."""

    model_config = ConfigDict(frozen=True)

    changed: bool
    """False for a repeated withdrawal, which records nothing: the first one's record stands."""

    announcement: OperatorAnnouncementResponse


def _response(row: Announcement) -> OperatorAnnouncementResponse:
    return OperatorAnnouncementResponse(
        announcement_id=row.id,
        title_en=row.title_en,
        title_ar=row.title_ar,
        body_en=row.body_en,
        body_ar=row.body_ar,
        published_at=row.created_at,
        published_by=row.published_by,
        publication_evidence=row.publication_evidence,
        withdrawn_at=row.withdrawn_at,
        withdrawn_by=row.withdrawn_by,
        withdrawal_evidence=row.withdrawal_evidence,
    )


def _admin_secret(request: Request) -> str | None:
    return accounts_runtime_of(request).settings.admin_api_secret


require_signed_request = operator_signature(_admin_secret, surface="admin")
"""Refuse anything that is not a valid signed request to the administrative surface, before its
payload is parsed — the same check, over the same secret, as `billing.admin`'s."""

SignedRequest = Depends(require_signed_request)
"""The dependency every announcement operation declares."""


@router.post(
    "/announcements",
    summary="Publish an announcement",
    status_code=status.HTTP_201_CREATED,
    dependencies=[SignedRequest],
)
async def publish_announcement(
    request: Request, body: PublishRequest
) -> OperatorAnnouncementResponse:
    """Publish a notice to every account, shown until it is withdrawn or the account closes it.

    `422` names what to change when the words fail the voice and parity checks
    (`announcements._checked`). Not idempotent: each call publishes a new announcement, so an
    operator whose request may not have landed lists the announcements before sending it again.
    """
    if (body.body_en is None) != (body.body_ar is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="the description needs both its English and its Arabic text, or neither",
        )
    async with runtime_of(request).database.session() as session:
        try:
            row = await announcements.publish(
                session,
                title=announcements.Wording(en=body.title_en, ar=body.title_ar),
                body=(
                    None
                    if body.body_en is None or body.body_ar is None
                    else announcements.Wording(en=body.body_en, ar=body.body_ar)
                ),
                operator=body.operator,
                evidence=body.evidence,
            )
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
            ) from error
        response = _response(row)
    return response


@router.get(
    "/announcements",
    summary="Every announcement, newest first",
    dependencies=[SignedRequest],
)
async def list_every_announcement(request: Request) -> list[OperatorAnnouncementResponse]:
    """Every announcement ever published, withdrawn ones included, newest first."""
    async with runtime_of(request).database.session() as session:
        rows = await announcements.every_announcement(session)
        responses = [_response(row) for row in rows]
    return responses


@router.post(
    "/announcements/{announcement_id}/withdraw",
    summary="Withdraw an announcement",
    dependencies=[SignedRequest],
)
async def withdraw_announcement(
    request: Request, announcement_id: uuid.UUID, body: WithdrawRequest
) -> WithdrawalResponse:
    """Stop showing an announcement to every account. Repeating it changes and records nothing."""
    async with runtime_of(request).database.session() as session:
        try:
            outcome = await announcements.withdraw(
                session,
                announcement_id,
                operator=body.operator,
                evidence=body.evidence,
                at=datetime.now(UTC),
            )
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
            ) from error
        if outcome is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        row, changed = outcome
        response = WithdrawalResponse(changed=changed, announcement=_response(row))
    return response


__all__ = ["router"]
