"""The administrative surface's account standing (§5.8): suspend, close and reopen an account.

Joins the machine-only surface `billing.admin` opened (§19.6): outside `/v1` and the published
schema, signed with the operator secret over the whole request, refused where `ADMIN_API_SECRET` is
absent. Every act names the operator and their evidence, and shutting an account out also carries
the reason the person will read, in both languages.

**Every act can be sent again.** One that finds the account standing that way already changes and
records nothing (`changed`), and sends the email if it has not gone (`emailed`). With a different
reason it is a `409`, unless the first one's email certainly did not go: then the corrected reason
is recorded as a new act and emailed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, StringConstraints

from eulen.accounts import standing
from eulen.accounts.copy import LocalisedText
from eulen.accounts.dependencies import runtime_of
from eulen.accounts.send_email_hook import account_email_hook
from eulen.security.signed_requests import operator_signature

router = APIRouter(
    prefix="/internal/v1/admin/accounts/{user_id}/standing",
    tags=["internal"],
    include_in_schema=False,
)

Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ReopenRequest(BaseModel):
    """Who is acting, and on what."""

    model_config = ConfigDict(extra="forbid")

    operator: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    evidence: Words
    """The report, ticket or decision the act answers. The person never sees it."""


class ReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    en: Words
    ar: Words


class ShutOutRequest(ReopenRequest):
    reason: ReasonBody
    """What the person is told, in both languages: what they did, and what would put it right."""


class ActResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: str
    reason_en: str | None
    reason_ar: str | None
    operator: str
    evidence: str
    at: datetime
    emailed_at: datetime | None


class StandingResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    suspended_at: datetime | None
    closed_at: datetime | None
    history: list[ActResponse]
    """Every act, newest first."""


class OutcomeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    changed: bool
    emailed: bool
    account: StandingResponse


def _admin_secret(request: Request) -> str | None:
    return runtime_of(request).settings.admin_api_secret


require_signed_request = operator_signature(_admin_secret, surface="admin")
"""Refuse anything that is not a valid signed request, before its payload is parsed."""

SignedRequest = Depends(require_signed_request)


async def _account(request: Request, user_id: uuid.UUID) -> StandingResponse:
    try:
        found = await standing.history(runtime_of(request).database, user_id)
    except standing.UnknownAccountError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from error
    return StandingResponse(
        user_id=user_id,
        suspended_at=found.suspended_at,
        closed_at=found.closed_at,
        history=[
            ActResponse(
                action=row.action,
                reason_en=row.reason_en,
                reason_ar=row.reason_ar,
                operator=row.operator,
                evidence=row.evidence,
                at=row.at,
                emailed_at=row.emailed_at,
            )
            for row in found.acts
        ],
    )


async def _act(
    request: Request,
    user_id: uuid.UUID,
    action: standing.Act,
    body: ReopenRequest,
    reason: ReasonBody | None = None,
) -> OutcomeResponse:
    try:
        outcome = await standing.act(
            runtime_of(request).database,
            account_email_hook(request).mailer,
            user_id=user_id,
            action=action,
            reason=LocalisedText(en=reason.en, ar=reason.ar) if reason is not None else None,
            operator=body.operator,
            evidence=body.evidence,
            at=datetime.now(UTC),
        )
    except standing.UnknownAccountError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from error
    except standing.ActConflictError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    return OutcomeResponse(
        changed=outcome.changed,
        emailed=outcome.emailed,
        account=await _account(request, user_id),
    )


@router.get("", dependencies=[SignedRequest])
async def read_standing(request: Request, user_id: uuid.UUID) -> StandingResponse:
    """How the account stands, and every act on it."""
    return await _account(request, user_id)


@router.post("/suspend", dependencies=[SignedRequest])
async def suspend_account(
    request: Request, user_id: uuid.UUID, body: ShutOutRequest
) -> OutcomeResponse:
    """Stop the account from being used until it is reopened. Its plan is left as it is."""
    return await _act(request, user_id, standing.Act.SUSPENDED, body, body.reason)


@router.post("/close", dependencies=[SignedRequest])
async def close_account(
    request: Request, user_id: uuid.UUID, body: ShutOutRequest
) -> OutcomeResponse:
    """Close the account for good, unless a review reopens it. Its plan stops renewing."""
    return await _act(request, user_id, standing.Act.CLOSED, body, body.reason)


@router.post("/reopen", dependencies=[SignedRequest])
async def reopen_account(
    request: Request, user_id: uuid.UUID, body: ReopenRequest
) -> OutcomeResponse:
    """Undo a suspension or a closure after a review."""
    return await _act(request, user_id, standing.Act.REOPENED, body)
